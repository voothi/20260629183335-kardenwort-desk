"""Phase 1 Red-Green SQLite, HTTP/controller, render, and hygiene tests for Step 4.5."""

import configparser
import csv
import json
import logging
import re
import time
import uuid
from pathlib import Path

import pytest

import kardenwort_controller as controller
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_reword as reword
import kardenwort_save_receipts as receipts
from kardenwort_db import KardenwortDB, QueryExecutionError
from kardenwort_desk import ErrorCode, StructuredError


REPO_ROOT = Path(__file__).resolve().parents[1]

MAPPING_TEXT = """[fields]
TokenOrder
Quotation
WordSource
WordSourceInflectedForm
WordDestination
WordSourceIPA
WordSourceMorphologyAI
WordSourcePOS
WordSourceGender
SentenceSourceIndex
SentenceSource
SentenceDestination
DeskSelected

[desk_columns]
TokenOrder=token_order
Quotation=quotation
WordSource=lemma
WordSourceInflectedForm=inflected
WordDestination=word_destination
WordSourceIPA=ipa
WordSourceMorphologyAI=morphology
WordSourcePOS=pos
WordSourceGender=gender
SentenceSourceIndex=sentence_index
SentenceSource=sentence
SentenceDestination=sentence_destination
DeskSelected=selected

[desk_editable]
editable_columns=WordSource,WordSourceInflectedForm,WordDestination,WordSourceIPA,WordSourceMorphologyAI,WordSourcePOS,WordSourceGender,DeskSelected
"""

HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "WordSourceInflectedForm",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "WordSourcePOS",
    "WordSourceGender",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "DeskSelected",
]


def _make_sqlite_env(tmp_path, *, split_gap_limit=None, provider="google"):
    results_dir = tmp_path / "results"
    fav_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    fav_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "kardenwort.db"
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(MAPPING_TEXT, encoding="utf-8")

    settings = {
        "default_language": "de",
        "default_target_language": "ru",
        "anki_mapping_file": str(mapping_path),
        "favorites_output_dir": str(fav_dir),
        "favorites_prefix": "",
        "save_to_favorites_on_export": "true",
        "send_to_anki_after_export": "false",
        "export_selection_mode": "selected",
    }
    if split_gap_limit is not None:
        settings["split_gap_limit"] = str(split_gap_limit)

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "settings": settings,
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "fallback_to_tsv": "false",
            },
            "project_structure": {"generated_results_dir": str(results_dir)},
            "pipeline": {"lemma_reprocess_provider": provider},
            "languages": {"de_prompt": "de_default"},
            "classification": {"enabled": "false"},
            "wordfill": {"enabled": "false"},
            "sentences_mode": {"enabled": "true", "delivery_mode": "container"},
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "services": {"intellifiller_server_url": "http://127.0.0.1:59999/enrich"},
            "environment": {"kardenwort_workspace": str(tmp_path)},
        }
    )
    resolved_paths = {
        "base_dir": tmp_path,
        "kardenwort_workspace": tmp_path,
        "results_dir": results_dir,
        "generated_results_dir": results_dir,
        "favorites_output_dir": fav_dir,
        "sqlite_db_path": db_path,
        "db_path": db_path,
        "anki_mapping_file": mapping_path,
        "migrations_dir": REPO_ROOT / "schemas" / "migrations",
        "storage_backend": "sqlite",
        "storage_fallback_to_tsv": False,
    }
    adapter = desk.SqliteStorageAdapter(cfg, resolved_paths, db_path=db_path)
    return cfg, resolved_paths, adapter


def _seed_beim_session(adapter, zid="20261204200001"):
    adapter.save_session(
        session_zid=zid,
        slug="beim-haus",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Beim Haus.",
        sentences=[
            {
                "sentence_index": 1,
                "sentence_source": "Beim Haus.",
                "sentence_destination": "У дома.",
            }
        ],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Beim",
                "inflected_form": "beim",
                "lemma": "bei",
                "word_destination": "у",
                "ipa": "/baɪ/",
                "pos": "prep.",
                "word_provenance": "corpus:wordfill",
                "selected": 0,
                "extra_fields": {"ConstituentRole": "preposition"},
            },
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Beim",
                "inflected_form": "beim",
                "lemma": "der",
                "word_destination": "этот",
                "ipa": "/deːɐ̯/",
                "pos": "art.",
                "word_provenance": "live:google",
                "selected": 0,
                "extra_fields": {"ConstituentRole": "article"},
            },
            {
                "sentence_index": 1,
                "token_order": 1,
                "quotation": "Haus",
                "inflected_form": "Haus",
                "lemma": "Haus",
                "word_destination": "дом",
                "ipa": "/haʊs/",
                "pos": "n.",
                "word_provenance": "live:google",
                "selected": 0,
                "extra_fields": {"ConstituentRole": "noun"},
            },
        ],
        zid=zid,
    )
    words = adapter.db.get_words_by_session(zid, parse_json=True)
    by_lemma = {w["lemma"]: w for w in words}
    return words, by_lemma


def _extract_json_island(html_text: str, script_id: str) -> dict:
    match = re.search(
        rf'<script id="{re.escape(script_id)}" type="application/json">\s*(.*?)\s*</script>',
        html_text,
        flags=re.DOTALL,
    )
    assert match is not None, f"Missing JSON island #{script_id}"
    return json.loads(match.group(1))


def _extract_window_config(html_text: str) -> dict:
    match = re.search(
        r'<script id="config-script">\s*window\.__CONFIG__\s*=\s*(.*?);\s*</script>',
        html_text,
        flags=re.DOTALL,
    )
    assert match is not None, "Missing #config-script window.__CONFIG__"
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# 1. SqliteStorageAdapter.save_session & KardenwortDB.batch_update_words
# ---------------------------------------------------------------------------


def test_save_session_expanded_contractions_direct_and_tabular_and_same_lemma_duplicate_guard(tmp_path):
    _, _, adapter = _make_sqlite_env(tmp_path)

    # Direct words= save for German "Beim" -> bei + der, plus re-save preserving distinct constituent state
    zid_de = "20261204200010"
    _words, by_lemma = _seed_beim_session(adapter, zid=zid_de)
    assert set(by_lemma) == {"bei", "der", "Haus"}
    assert by_lemma["bei"]["token_order"] == 0 and by_lemma["der"]["token_order"] == 0

    adapter.save_session(
        session_zid=zid_de,
        slug="beim-haus",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Beim Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Beim Haus."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "bei", "word_destination": None},
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "der", "word_destination": None},
            {"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "word_destination": None},
        ],
        zid=zid_de,
    )
    reloaded_de = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid_de, parse_json=True)}
    assert reloaded_de["bei"]["word_provenance"] == "corpus:wordfill"
    assert reloaded_de["der"]["word_provenance"] == "live:google"
    assert reloaded_de["bei"]["extra_fields"] == {"ConstituentRole": "preposition"}
    assert reloaded_de["der"]["extra_fields"] == {"ConstituentRole": "article"}

    # Direct words= save for English "We're" -> we + be
    zid_en = "20261204200011"
    adapter.save_session(
        session_zid=zid_en,
        slug="were-here",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text="We're here.",
        sentences=[{"sentence_index": 1, "sentence_source": "We're here."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "We're", "lemma": "we", "word_destination": "мы"},
            {"sentence_index": 1, "token_order": 0, "quotation": "We're", "lemma": "be", "word_destination": "быть"},
        ],
        zid=zid_en,
    )
    en_words = adapter.db.get_words_by_session(zid_en)
    assert [(w["sentence_index"], w["token_order"], w["lemma"]) for w in en_words] == [
        (1, 0, "we"),
        (1, 0, "be"),
    ]

    # Tabular headers=/data_rows= save for "Beim" -> bei + der
    zid_tab = "20261204200012"
    tab_headers = HEADERS + ["CustomTag"]
    tab_rows = [
        ["0", "Beim", "bei", "beim", "у", "/baɪ/", "", "prep.", "", "1", "Beim Haus.", "У дома.", "0", "tag-bei"],
        ["0", "Beim", "der", "beim", "этот", "/deːɐ̯/", "", "art.", "", "1", "Beim Haus.", "У дома.", "0", "tag-der"],
    ]
    adapter.save_session(
        session_zid=zid_tab,
        slug="beim-tabular",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Beim Haus.",
        headers=tab_headers,
        data_rows=tab_rows,
        row_provenances={(1, 0, "bei"): "corpus:wordfill", (1, 0, "der"): "live:deepl"},
        zid=zid_tab,
    )
    tab_by_lemma = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid_tab, parse_json=True)}
    assert tab_by_lemma["bei"]["word_provenance"] == "corpus:wordfill"
    assert tab_by_lemma["der"]["word_provenance"] == "live:deepl"
    assert tab_by_lemma["bei"]["extra_fields"]["CustomTag"] == "tag-bei"
    assert tab_by_lemma["der"]["extra_fields"]["CustomTag"] == "tag-der"

    # Same-lemma duplicates must fail fast in both direct and tabular paths
    with pytest.raises(StructuredError) as exc_direct:
        adapter.save_session(
            session_zid="20261204200013",
            source_language="de",
            target_language="ru",
            sentences=[{"sentence_index": 1, "sentence_source": "Beim."}],
            words=[
                {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "bei"},
                {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "Bei"},
            ],
        )
    assert exc_direct.value.error_code == ErrorCode.INVALID_STATE

    with pytest.raises(StructuredError) as exc_tab:
        adapter.save_session(
            session_zid="20261204200014",
            source_language="de",
            target_language="ru",
            headers=HEADERS,
            data_rows=[
                ["0", "Beim", "bei", "beim", "у", "", "", "", "", "1", "Beim.", "", "0"],
                ["0", "Beim", "Bei", "beim", "у", "", "", "", "", "1", "Beim.", "", "0"],
            ],
        )
    assert exc_tab.value.error_code == ErrorCode.INVALID_STATE

    # Distinct lemmas with mismatched quotations at shared (1, 0) must fail fast
    with pytest.raises(StructuredError) as exc_quot_direct:
        adapter.save_session(
            session_zid="20261204200015",
            source_language="de",
            target_language="ru",
            sentences=[{"sentence_index": 1, "sentence_source": "Haus Baum."}],
            words=[
                {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus"},
                {"sentence_index": 1, "token_order": 0, "quotation": "Baum", "lemma": "Baum"},
            ],
        )
    assert exc_quot_direct.value.error_code == ErrorCode.INVALID_STATE

    with pytest.raises(StructuredError) as exc_quot_tab:
        adapter.save_session(
            session_zid="20261204200016",
            source_language="de",
            target_language="ru",
            headers=HEADERS,
            data_rows=[
                ["0", "Haus", "Haus", "Haus", "дом", "", "", "", "", "1", "Haus Baum.", "", "0"],
                ["0", "Baum", "Baum", "Baum", "дерево", "", "", "", "", "1", "Haus Baum.", "", "0"],
            ],
        )
    assert exc_quot_tab.value.error_code == ErrorCode.INVALID_STATE


def test_db_batch_update_words_contraction_disambiguation_and_ambiguity_guard(tmp_path):
    _, _, adapter = _make_sqlite_env(tmp_path)
    zid = "20261204200020"
    _, by_lemma = _seed_beim_session(adapter, zid=zid)

    # Disambiguated by word_id / id
    count = adapter.db.batch_update_words(
        zid,
        [{"id": by_lemma["der"]["id"], "sentence_index": 1, "token_order": 0, "updates": {"word_destination": "определённый", "CustomNote": "id-updated"}}],
    )
    assert count == 1
    after_id = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid, parse_json=True)}
    assert after_id["der"]["word_destination"] == "определённый"
    assert after_id["der"]["extra_fields"]["CustomNote"] == "id-updated"
    assert after_id["bei"]["word_destination"] == "у"
    assert "CustomNote" not in after_id["bei"]["extra_fields"]

    # Disambiguated by target_lemma (case-insensitive)
    count = adapter.db.batch_update_words(
        zid,
        [{"sentence_index": 1, "token_order": 0, "target_lemma": "DER", "updates": {"word_destination": "артикль", "CustomTag": "lemma-updated"}}],
    )
    assert count == 1
    after_lemma = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid, parse_json=True)}
    assert after_lemma["der"]["word_destination"] == "артикль"
    assert after_lemma["der"]["extra_fields"]["CustomTag"] == "lemma-updated"
    assert after_lemma["bei"]["word_destination"] == "у"
    assert "CustomTag" not in after_lemma["bei"]["extra_fields"]

    # Single-constituent coordinate continues working without extra disambiguators
    assert adapter.db.batch_update_words(
        zid,
        [{"sentence_index": 1, "token_order": 1, "updates": {"word_destination": "здание"}}],
    ) == 1
    assert {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}["Haus"]["word_destination"] == "здание"

    # Ambiguous direct-col or custom-col update on shared coordinate must fail fast without touching siblings
    snapshot_before = adapter.db.get_words_by_session(zid)
    for bad_item in (
        {"sentence_index": 1, "token_order": 0, "updates": {"word_destination": "OVERWRITE"}},
        {"token_order": 0, "updates": {"word_destination": "OVERWRITE"}},
        {"sentence_index": 1, "token_order": 0, "updates": {"CustomNote": "OVERWRITE"}},
    ):
        with pytest.raises(QueryExecutionError) as exc:
            adapter.db.batch_update_words(zid, [bad_item])
        assert exc.value.error_code == "AMBIGUOUS_OCCURRENCE"
        assert adapter.db.get_words_by_session(zid) == snapshot_before

    # Cross-session word_id must never leak into another session
    other_zid = "20261204200021"
    _, other_by_lemma = _seed_beim_session(adapter, zid=other_zid)
    assert (
        adapter.db.batch_update_words(
            zid,
            [{"word_id": other_by_lemma["der"]["id"], "updates": {"word_destination": "LEAK"}}],
        )
        == 0
    )
    assert {w["lemma"]: w["word_destination"] for w in adapter.db.get_words_by_session(other_zid)}["der"] == "этот"


# ---------------------------------------------------------------------------
# 2. SqliteStorageAdapter update_word, update_word_selection, persist_word_deletion
# ---------------------------------------------------------------------------


def test_sqlite_adapter_update_selection_delete_contraction_disambiguation(tmp_path):
    _, _, adapter = _make_sqlite_env(tmp_path)
    zid = "20261204200030"
    _, by_lemma = _seed_beim_session(adapter, zid=zid)

    # update_word disambiguated by target_lemma and word_id (direct + extra_fields)
    assert adapter.update_word(zid, 1, 0, "WordDestination", "артикль-1", target_lemma="der") is True
    assert adapter.update_word(zid, 1, 0, "CustomCol", "note-der", word_id=by_lemma["der"]["id"]) is True
    state1 = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid, parse_json=True)}
    assert state1["der"]["word_destination"] == "артикль-1"
    assert state1["der"]["extra_fields"]["CustomCol"] == "note-der"
    assert state1["bei"]["word_destination"] == "у"
    assert "CustomCol" not in state1["bei"]["extra_fields"]

    # update_word un-disambiguated fails fast
    with pytest.raises(StructuredError) as exc_upd:
        adapter.update_word(zid, 1, 0, "WordDestination", "OVERWRITE")
    assert exc_upd.value.error_code == ErrorCode.INVALID_STATE
    assert adapter.db.get_words_by_session(zid, parse_json=True) == list(state1.values())

    # update_word_selection disambiguated by target_lemma and word_id
    assert adapter.update_word_selection(zid, 1, 0, True, target_lemma="bei") is True
    state2 = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert state2["bei"]["selected"] == 1
    assert state2["der"]["selected"] == 0

    assert adapter.update_word_selection(zid, 1, 0, False, word_id=by_lemma["bei"]["id"]) is True
    state3 = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert state3["bei"]["selected"] == 0 and state3["der"]["selected"] == 0

    # Ambiguous child selection fails fast without mutating siblings
    with pytest.raises(StructuredError) as exc_sel:
        adapter.update_word_selection(zid, 1, 0, True)
    assert exc_sel.value.error_code == ErrorCode.INVALID_STATE
    assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid)} == {
        "bei": 0,
        "der": 0,
        "Haus": 0,
    }

    # persist_word_deletion ambiguous raises INVALID_STATE leaving both intact
    with pytest.raises(StructuredError) as exc_del:
        adapter.persist_word_deletion(zid, 1, 0, True)
    assert exc_del.value.error_code == ErrorCode.INVALID_STATE
    assert len(adapter.db.get_words_by_session(zid)) == 3

    # persist_word_deletion disambiguated removes only target and restores cleanly
    removed = adapter.persist_word_deletion(zid, 1, 0, True, target_lemma="der")
    assert len(removed) == 1 and removed[0]["lemma"] == "der"
    remaining = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert set(remaining) == {"bei", "Haus"}

    adapter.persist_word_deletion(zid, 1, 0, False, restore=removed)
    restored = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert set(restored) == {"bei", "der", "Haus"}

    # Overview selection with mismatched target_lemma must return False instead of falling back to an unrelated row
    assert (
        adapter.update_word_selection(
            zid,
            0,
            0,
            True,
            overview=True,
            target_sentence_idx=1,
            target_lemma="nonexistent",
        )
        is False
    )
    assert adapter.get_overview_selection_coords(zid) == set()


# ---------------------------------------------------------------------------
# 3. core_edit_save & SaveReceipt constituent isolation
# ---------------------------------------------------------------------------


def test_core_edit_save_contraction_inline_edit_selection_delete_and_receipt(tmp_path):
    cfg, paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261204200040"
    _, by_lemma = _seed_beim_session(adapter, zid=zid)

    # Inline translation (occurrence-aware save_inline_word path) + IPA (adapter.update_word path)
    res_edit = desk.core_edit_save(
        zid,
        [
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der", "column": "WordDestination", "value": "определённый артикль"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "word_id": by_lemma["bei"]["id"], "column": "WordSourceIPA", "value": "/baɪ̯/"},
        ],
        cfg,
        paths,
        zid=zid,
    )
    assert res_edit["status"] == "success"
    after_edit = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert after_edit["der"]["word_destination"] == "определённый артикль"
    assert after_edit["bei"]["word_destination"] == "у"
    assert after_edit["bei"]["ipa"] == "/baɪ̯/"
    assert after_edit["der"]["ipa"] == "/deːɐ̯/"

    # Ambiguous inline edit must fail fast without modifying either constituent
    before_ambig = adapter.db.get_words_by_session(zid)
    with pytest.raises(StructuredError) as exc_ambig:
        desk.core_edit_save(
            zid,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "WordDestination", "value": "BAD"}],
            cfg,
            paths,
            zid=zid,
        )
    assert exc_ambig.value.error_code == ErrorCode.INVALID_STATE
    assert adapter.db.get_words_by_session(zid) == before_ambig

    # Direct save_inline_word without word_id/target_lemma on shared contraction must fail fast
    restored_bundle = adapter.restore_session(zid)
    with adapter.db.get_connection(zid=zid) as conn:
        with pytest.raises(StructuredError) as exc_direct_inline:
            desk.save_inline_word(adapter, zid, 1, 0, "WordDestination", "BAD", restored_bundle, cfg, zid, conn)
        assert exc_direct_inline.value.error_code == ErrorCode.INVALID_STATE

    # Disambiguated selection delta
    res_sel = desk.core_edit_save(
        zid,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "column": "DeskSelected", "value": 1}],
        cfg,
        paths,
        zid=zid,
    )
    assert res_sel["status"] == "success"
    after_sel = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert after_sel["bei"]["selected"] == 1 and after_sel["der"]["selected"] == 0

    # Ambiguous _delete delta must fail fast
    with pytest.raises(StructuredError) as exc_del:
        desk.core_edit_save(
            zid,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True}],
            cfg,
            paths,
            zid=zid,
        )
    assert exc_del.value.error_code == ErrorCode.INVALID_STATE
    assert len(adapter.db.get_words_by_session(zid)) == 3

    # Disambiguated _delete + SaveReceipt undo restoration while sibling remains at (1, 0)
    req_id = f"{int(time.time())}-{uuid.uuid4().hex}"
    delete_deltas = [
        {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der", "column": "_delete", "value": True}
    ]
    del_receipt = receipts.SaveReceipt.from_snapshot(req_id, zid, delete_deltas, res_sel["fingerprint"], "de")
    res_del = desk.core_edit_save(zid, delete_deltas, cfg, paths, zid=zid, receipt=del_receipt)
    assert res_del["status"] == "success"
    assert [w["lemma"] for w in adapter.db.get_words_by_session(zid)] == ["bei", "Haus"]

    undo_deltas = [
        {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der", "column": "_delete", "value": False, "restore_receipt": req_id}
    ]
    undo_receipt = receipts.SaveReceipt.from_snapshot(
        f"{int(time.time())}-{uuid.uuid4().hex}", zid, undo_deltas, res_del["fingerprint"], "de"
    )
    res_undo = desk.core_edit_save(zid, undo_deltas, cfg, paths, zid=zid, receipt=undo_receipt)
    assert res_undo["status"] == "success"
    restored_after_undo = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert set(restored_after_undo) == {"bei", "der", "Haus"}
    assert restored_after_undo["der"]["word_destination"] == "определённый артикль"


# ---------------------------------------------------------------------------
# 4. Re-word & Export contraction disambiguation
# ---------------------------------------------------------------------------


def test_reword_core_and_session_contraction_disambiguation_and_duplicate_rejection(tmp_path, monkeypatch):
    cfg, paths, adapter = _make_sqlite_env(tmp_path, provider="google")
    zid = "20261204200050"
    _words, _by_lemma = _seed_beim_session(adapter, zid=zid)

    restored = adapter.restore_session(zid)
    r_headers, r_rows = reword.restored_manifest_rows(restored)

    # Pure reword helpers resolve distinct-lemma contractions cleanly
    keys = reword.row_keys(r_rows, r_headers, "SentenceSourceIndex", lemma_field="WordSource")
    assert keys == [(1, 0, "bei"), (1, 0, "der"), (1, 1)]

    sel = reword.resolve_selection(
        r_rows,
        r_headers,
        targets=[{"session_zid": zid, "sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
        sentence_field="SentenceSourceIndex",
        lemma_field="WordSource",
    )
    assert sel.keys == ((1, 0, "der"),)
    assert sel.rows == (1,)

    # Same-lemma duplicates still raise InvalidRewordTarget
    dup_rows = [list(r_rows[0]), list(r_rows[0])]
    dup_rows[1][r_headers.index("WordSource")] = "Bei"
    with pytest.raises(reword.InvalidRewordTarget, match="Duplicate occurrence identity in manifest"):
        reword.row_keys(dup_rows, r_headers, "SentenceSourceIndex", lemma_field="WordSource")

    # Distinct lemmas with mismatched quotations sharing (1, 0) also fail fast
    mismatch_quot_rows = [list(r_rows[0]), list(r_rows[1])]
    mismatch_quot_rows[0][r_headers.index("Quotation")] = "Haus"
    mismatch_quot_rows[0][r_headers.index("WordSource")] = "Haus"
    mismatch_quot_rows[1][r_headers.index("Quotation")] = "Baum"
    mismatch_quot_rows[1][r_headers.index("WordSource")] = "Baum"
    with pytest.raises(reword.InvalidRewordTarget, match="Duplicate occurrence identity in manifest"):
        reword.row_keys(mismatch_quot_rows, r_headers, "SentenceSourceIndex", lemma_field="WordSource")

    # Un-disambiguated shared target raises InvalidRewordTarget
    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_selection(
            r_rows,
            r_headers,
            targets=[{"sentence_idx": 1, "token_order": 0}],
            sentence_field="SentenceSourceIndex",
            lemma_field="WordSource",
        )

    # Fast-provider reword_session targeting only "der"
    fast_calls = []

    def fake_fast(lemmas, *args, **kwargs):
        fast_calls.append(list(lemmas))
        return {lem: f"fast-{lem}" for lem in lemmas}

    monkeypatch.setattr(controller, "translate_lemmas_fast_path", fake_fast)
    arbiter = controller.SessionArbiter(cfg, paths, wordfill_cfg={"enabled": False})
    arbiter.storage_adapter = adapter
    try:
        res_fast = arbiter.reword_session(
            session_zid=zid,
            language="de",
            sentence_idx=1,
            target_coordinates=[{"session_zid": zid, "sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
        )
        assert res_fast["status"] == "success"
        assert fast_calls == [["der"]]
        after_fast = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
        assert after_fast["der"]["word_destination"] == "fast-der"
        assert after_fast["bei"]["word_destination"] == "у"

        # Un-disambiguated shared coordinate fails fast BEFORE calling provider
        fast_calls.clear()
        with pytest.raises(StructuredError) as exc_bad:
            arbiter.reword_session(
                session_zid=zid,
                language="de",
                sentence_idx=1,
                target_coordinates=[{"session_zid": zid, "sentence_idx": 1, "token_order": 0}],
            )
        assert exc_bad.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert fast_calls == []

        # IntelliFiller provider path updating BOTH constituents via selected_rows=[0, 1]
        cfg.set("pipeline", "lemma_reprocess_provider", "intellifiller")
        if_calls = []

        def fake_query(rows, **kwargs):
            if_calls.append([r["WordSource"] for r in rows])
            return {
                "status": "success",
                "enriched_rows": [
                    {"row_id": r["row_id"], "WordDestination": f"if-{r['WordSource']}"}
                    for r in rows
                ],
            }

        monkeypatch.setattr(desk, "query_intellifiller_server", fake_query)
        res_if = arbiter.reword_session(
            session_zid=zid,
            selected_rows=[0, 1],
            language="de",
            sentence_idx=1,
        )
        assert res_if["status"] == "success"
        assert if_calls == [["bei", "der"]]
        after_if = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
        assert after_if["bei"]["word_destination"] == "if-bei"
        assert after_if["der"]["word_destination"] == "if-der"
        assert after_if["Haus"]["word_destination"] == "дом"
    finally:
        arbiter.enrichment_queue.shutdown(wait=True)


def test_export_contraction_disambiguation_and_ambiguity_rejection(tmp_path):
    cfg, paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261204200060"
    _seed_beim_session(adapter, zid=zid)

    restored = adapter.restore_session(zid)
    r_headers, r_rows = reword.restored_manifest_rows(restored)

    assert reword.resolve_export_selection(
        r_rows,
        r_headers,
        targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
        lemma_field="WordSource",
    ) == (1,)

    assert reword.resolve_export_selection(
        r_rows,
        r_headers,
        selected_rows=[0],
        rendered_manifest=(r_headers, r_rows),
        lemma_field="WordSource",
    ) == (0,)

    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_export_selection(
            r_rows,
            r_headers,
            targets=[{"sentence_idx": 1, "token_order": 0}],
            lemma_field="WordSource",
        )

    # Un-disambiguated shared coordinate fails fast before exporting
    with pytest.raises(StructuredError) as exc_exp:
        desk.core_export(
            zid,
            selected_row_ids=None,
            config=cfg,
            resolved_paths=paths,
            target_coordinates=[{"session_zid": zid, "sentence_idx": 1, "token_order": 0}],
            language="de",
        )
    assert exc_exp.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert list(paths["favorites_output_dir"].glob("*.tsv")) == []

    # Disambiguated core_export exports ONLY "der" and updates ONLY "der" selected=1
    res_single = desk.core_export(
        zid,
        selected_row_ids=None,
        config=cfg,
        resolved_paths=paths,
        target_coordinates=[{"session_zid": zid, "sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
        language="de",
    )
    assert res_single.get("delivery_state") == "favorites_saved"
    fav_files = list(paths["favorites_output_dir"].glob("*.tsv"))
    assert len(fav_files) == 1
    tsv_lines = [line for line in fav_files[0].read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
    exported_rows = list(csv.DictReader(tsv_lines, delimiter="\t"))
    assert [row["WordSource"] for row in exported_rows] == ["der"]

    words_after_single = {w["lemma"]: w for w in adapter.db.get_words_by_session(zid)}
    assert words_after_single["der"]["selected"] == 1
    assert words_after_single["bei"]["selected"] == 0

    # Exporting both constituents via selected_row_ids=[0, 1] exports both
    fav_files[0].unlink()
    res_both = desk.core_export(
        zid,
        selected_row_ids=[0, 1],
        config=cfg,
        resolved_paths=paths,
        language="de",
    )
    assert res_both.get("delivery_state") == "favorites_saved"
    fav_files_both = list(paths["favorites_output_dir"].glob("*.tsv"))
    tsv_lines_both = [line for line in fav_files_both[0].read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
    exported_both = list(csv.DictReader(tsv_lines_both, delimiter="\t"))
    assert [row["WordSource"] for row in exported_both] == ["bei", "der"]


# ---------------------------------------------------------------------------
# 5. split_gap_limit config propagation across all 3 render flows
# ---------------------------------------------------------------------------


def test_split_gap_limit_propagated_across_all_three_render_flows(tmp_path):
    assert desk.resolve_ui_config(None)["split_gap_limit"] == 60

    cfg_default, paths_default, adapter = _make_sqlite_env(tmp_path, split_gap_limit=None)
    cfg_42, paths_42, _ = _make_sqlite_env(tmp_path / "custom42", split_gap_limit=42)
    cfg_0 = configparser.ConfigParser()
    cfg_0.read_dict({"settings": {"split_gap_limit": "0"}, "storage": {"backend": "sqlite"}})

    assert desk.resolve_ui_config(cfg_42)["split_gap_limit"] == 42
    assert desk.resolve_ui_config(cfg_0)["split_gap_limit"] == 0

    zid = "20261204200070"
    _seed_beim_session(adapter, zid=zid)

    # 1. _run_render_flow_impl / run_render_flow: default 60, custom 42, explicit override 30
    html_default = desk.run_render_flow(
        text="Beim Haus.",
        language="de",
        zid=zid,
        text_mode="single",
        config=cfg_default,
        resolved_paths=paths_default,
        tsv_path=zid,
        spawn_children=False,
    )
    assert _extract_json_island(html_default, "kardenwort-bootstrap")["split_gap_limit"] == 60
    assert _extract_json_island(html_default, "kardenwort-bootstrap")["ui_config"]["split_gap_limit"] == 60
    assert _extract_json_island(html_default, "ui-config")["split_gap_limit"] == 60
    assert _extract_window_config(html_default)["split_gap_limit"] == 60

    # Seed second workspace DB for custom 42 render
    adapter_42 = desk.SqliteStorageAdapter(cfg_42, paths_42, db_path=paths_42["sqlite_db_path"])
    _seed_beim_session(adapter_42, zid="20261204200071")
    html_42 = desk.run_render_flow(
        text="Beim Haus.",
        language="de",
        zid="20261204200071",
        text_mode="single",
        config=cfg_42,
        resolved_paths=paths_42,
        tsv_path="20261204200071",
        spawn_children=False,
    )
    assert _extract_json_island(html_42, "kardenwort-bootstrap")["split_gap_limit"] == 42
    assert _extract_json_island(html_42, "kardenwort-bootstrap")["ui_config"]["split_gap_limit"] == 42
    assert _extract_json_island(html_42, "ui-config")["split_gap_limit"] == 42
    assert _extract_window_config(html_42)["split_gap_limit"] == 42

    html_override = desk.run_render_flow(
        text="Beim Haus.",
        language="de",
        zid="20261204200071",
        text_mode="single",
        config=cfg_42,
        resolved_paths=paths_42,
        tsv_path="20261204200071",
        split_gap_limit=30,
        spawn_children=False,
    )
    assert _extract_json_island(html_override, "kardenwort-bootstrap")["split_gap_limit"] == 30
    assert _extract_window_config(html_override)["split_gap_limit"] == 30

    # 2. render_declarative_web_shell: default 60 when missing, custom 42 preserved
    shell_default = desk.render_declarative_web_shell(
        {
            "ui_config": {"theme": "dark"},
            "session_data": {"zid": zid, "session_zid": zid, "language": "de", "target_lang": "ru", "headers": [], "data_rows": []},
        }
    )
    assert _extract_json_island(shell_default, "kardenwort-bootstrap")["split_gap_limit"] == 60
    assert _extract_json_island(shell_default, "kardenwort-bootstrap")["ui_config"]["split_gap_limit"] == 60
    assert _extract_json_island(shell_default, "ui-config")["split_gap_limit"] == 60
    assert _extract_window_config(shell_default)["split_gap_limit"] == 60

    shell_42 = desk.render_declarative_web_shell(
        {
            "ui_config": {"theme": "dark", "split_gap_limit": 42},
            "session_data": {"zid": zid, "session_zid": zid, "language": "de", "target_lang": "ru", "headers": [], "data_rows": []},
        }
    )
    assert _extract_json_island(shell_42, "kardenwort-bootstrap")["split_gap_limit"] == 42
    assert _extract_json_island(shell_42, "kardenwort-bootstrap")["ui_config"]["split_gap_limit"] == 42
    assert _extract_json_island(shell_42, "ui-config")["split_gap_limit"] == 42
    assert _extract_window_config(shell_42)["split_gap_limit"] == 42

    # 3. _render_lookup_html_impl: default 60 and custom 42
    lookup_default = desk._render_lookup_html_impl(
        text="Beim Haus.",
        language="de",
        target_lang="ru",
        config=cfg_default,
        resolved_paths=paths_default,
        zid=zid,
        goldendict={},
        comments=[],
        headers=["Quotation", "WordSource", "WordSourceInflectedForm", "WordDestination", "SentenceSourceIndex", "SentenceSource", "TokenOrder"],
        data_rows=[["Beim", "bei", "beim", "у", "1", "Beim Haus.", "0"]],
        sentence_translation="У дома.",
        session_zid=zid,
    )
    assert _extract_json_island(lookup_default, "kardenwort-bootstrap")["split_gap_limit"] == 60
    assert _extract_json_island(lookup_default, "kardenwort-bootstrap")["ui_config"]["split_gap_limit"] == 60
    assert _extract_json_island(lookup_default, "ui-config")["split_gap_limit"] == 60
    assert _extract_window_config(lookup_default)["split_gap_limit"] == 60

    lookup_42 = desk._render_lookup_html_impl(
        text="Beim Haus.",
        language="de",
        target_lang="ru",
        config=cfg_42,
        resolved_paths=paths_42,
        zid="20261204200071",
        goldendict={},
        comments=[],
        headers=["Quotation", "WordSource", "WordSourceInflectedForm", "WordDestination", "SentenceSourceIndex", "SentenceSource", "TokenOrder"],
        data_rows=[["Beim", "bei", "beim", "у", "1", "Beim Haus.", "0"]],
        sentence_translation="У дома.",
        session_zid="20261204200071",
    )
    assert _extract_json_island(lookup_42, "kardenwort-bootstrap")["split_gap_limit"] == 42
    assert _extract_json_island(lookup_42, "kardenwort-bootstrap")["ui_config"]["split_gap_limit"] == 42
    assert _extract_json_island(lookup_42, "ui-config")["split_gap_limit"] == 42
    assert _extract_window_config(lookup_42)["split_gap_limit"] == 42


# ---------------------------------------------------------------------------
# 6. Backend hygiene: blended WordFill guard & IntelliFiller batch size
# ---------------------------------------------------------------------------


def test_blended_wordfill_inflected_and_quotation_counts_without_silent_catch(monkeypatch):
    headers = ["Quotation", "WordSource", "WordSourceInflectedForm", "WordDestination", "SentenceSource"]
    roles = {
        "quotation": "Quotation",
        "lemma": "WordSource",
        "inflected": "WordSourceInflectedForm",
        "word_translation": "WordDestination",
        "sentence": "SentenceSource",
    }
    blended = {"WordDestination": "went, walked"}

    # Inflected word occurring twice must return False (do NOT treat as single occurrence)
    row_multi_inf = ["ging", "gehen", "ging", "", "Er ging hin und ging zurück."]
    assert desk.is_blended_wordfill_match_for_single_occurrence(row_multi_inf, headers, roles, "gehen", blended) is False

    # Comma-separated inflected forms occurring twice
    row_comma_inf = ["ging", "gehen", "ging, gehst", "", "Er ging und du gehst."]
    assert desk.is_blended_wordfill_match_for_single_occurrence(row_comma_inf, headers, roles, "gehen", blended) is False

    # Quotation fallback when inflected column is empty
    row_quot_multi = ["ging", "gehen", "", "", "Er ging hin und ging zurück."]
    assert desk.is_blended_wordfill_match_for_single_occurrence(row_quot_multi, headers, roles, "gehen", blended) is False

    # Single-occurrence inflected word returns True
    row_single_inf = ["ging", "gehen", "ging", "", "Er ging nach Hause."]
    assert desk.is_blended_wordfill_match_for_single_occurrence(row_single_inf, headers, roles, "gehen", blended) is True

    # Tokenization exceptions must propagate instead of silently returning False
    def _boom(*_args, **_kwargs):
        raise RuntimeError("tokenizer failure")

    monkeypatch.setattr(desk.tok, "build_word_list_internal", _boom)
    with pytest.raises(RuntimeError, match="tokenizer failure"):
        desk.is_blended_wordfill_match_for_single_occurrence(row_single_inf, headers, roles, "gehen", blended)


def test_resolve_intellifiller_batch_size_warns_on_clamp_and_raises_on_non_int(caplog):
    high_cfg = configparser.ConfigParser()
    high_cfg.read_dict({"settings": {"intellifiller_batch_size": "120"}})
    with caplog.at_level(logging.WARNING, logger="kardenwort_enrichment"):
        caplog.clear()
        assert enrichment.resolve_intellifiller_batch_size(high_cfg) == 25
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)

    zero_cfg = configparser.ConfigParser()
    zero_cfg.read_dict({"settings": {"intellifiller_batch_size": "0"}})
    with caplog.at_level(logging.WARNING, logger="kardenwort_enrichment"):
        caplog.clear()
        assert enrichment.resolve_intellifiller_batch_size(zero_cfg) == 1
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)

    ok_cfg = configparser.ConfigParser()
    ok_cfg.read_dict({"settings": {"intellifiller_batch_size": "10"}})
    with caplog.at_level(logging.WARNING, logger="kardenwort_enrichment"):
        caplog.clear()
        assert enrichment.resolve_intellifiller_batch_size(ok_cfg) == 10
    assert caplog.records == []

    bad_cfg = configparser.ConfigParser()
    bad_cfg.read_dict({"settings": {"intellifiller_batch_size": "abc"}})
    with pytest.raises(ValueError):
        enrichment.resolve_intellifiller_batch_size(bad_cfg)
