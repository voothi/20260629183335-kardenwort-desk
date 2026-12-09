"""
Unit tests for Clean Translation View Context Isolation.
Verifies that sentence context padding (anki_context_words_before/after)
remains strictly contained in tabular Anki card fields (data_rows / SentenceDestination),
while the UI Translation view and sentences table (sentence_destination) present clean,
unpadded 1:1 sentence translations across initial render and progressive worker updates.
"""

import configparser
import json
import re
import pytest
from pathlib import Path
from unittest.mock import patch

import kardenwort_desk as desk
from kardenwort_db import KardenwortDB


@pytest.fixture
def mock_clean_context_env(tmp_path):
    """Sets up a clean test environment with SQLite storage and context padding enabled."""
    db_path = tmp_path / "kardenwort.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"

    mapping_content = """
[fields]
Quotation = 1
WordSource = 2
WordDestination = 6
SentenceSource = 10
SentenceDestination = 13
SentenceDestination2 = 16
SentenceSourceIndex = 81
DeskSelected = 84

[desk_columns]
SentenceDestination = sentence_destination
SentenceDestination2 = sentence_destination2
SentenceSourceIndex = sentence_index
"""
    mapping_path.write_text(mapping_content, encoding="utf-8")

    config = configparser.ConfigParser()
    config.add_section("settings")
    config.set("settings", "storage_backend", "sqlite")
    config.set("settings", "anki_context_mode", "single")
    config.set("settings", "anki_context_words_before", "5")
    config.set("settings", "anki_context_words_after", "5")
    config.set("settings", "anki_translated_context_words_before", "5")
    config.set("settings", "anki_translated_context_words_after", "5")
    config.set("settings", "normalize_bracket_spacing", "true")
    config.set("settings", "default_language", "de")
    config.set("settings", "default_target_language", "en")

    config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    # Explicit native compatibility sink; SQLite browser sessions are diskless.
    config.add_section("server")
    config.set("server", "update_delivery", "desktop_file")

    config.add_section("pipeline")
    config.set("pipeline", "text_base_provider", "google")
    config.set("pipeline", "lemma_base_provider", "google")

    config.add_section("triggers")
    config.set("triggers", "run_text_translation", "auto")
    config.set("triggers", "run_lemma_base_translation", "auto")
    config.set("triggers", "run_lemma_enrichment", "auto")

    config.add_section("languages")
    config.set("languages", "de_prompt", "german")
    config.set("languages", "en_prompt", "english")

    resolved_paths = {
        "anki_mapping_file": str(mapping_path),
        "results_dir": str(results_dir),
        "sqlite_db_path": str(db_path),
        "kardenwort_workspace": tmp_path,
    }

    return {
        "tmp_path": tmp_path,
        "db_path": db_path,
        "results_dir": results_dir,
        "config": config,
        "resolved_paths": resolved_paths,
    }


def test_write_update_js_resolves_clean_translation_from_sqlite(mock_clean_context_env):
    """Verifies write_update_js prioritizes SQLite clean sentence_destination over padded data_rows."""
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]

    adapter = desk.get_storage_adapter(config, resolved_paths)
    session_zid = "20260822190001"

    headers = [
        "Quotation", "WordSource", "WordDestination", "SentenceSource",
        "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"
    ]
    # Padded data rows containing context padding
    data_rows = [
        ["", "Haus", "house", "Vorwort Das Haus Nachwort", "Padded Before This is the house Padded After", "", "1", "1"]
    ]

    # Store session with clean sentence in DB, but padded row in data_rows
    adapter.save_session(
        session_zid=session_zid,
        slug="test-house",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=headers,
        data_rows=data_rows,
        sentences=[{
            "session_zid": session_zid,
            "sentence_index": 1,
            "sentence_source": "Das Haus.",
            "sentence_destination": "This is the house.",
            "sentence_destination2": "Padded Before This is the house Padded After",
        }],
        zid=session_zid,
    )

    tsv_path = env["results_dir"] / f"{session_zid}-test-house.de.tsv"
    role_fields = {
        "sentence_destination": "SentenceDestination",
        "sentence_index": "SentenceSourceIndex",
        "lemma": "WordSource",
        "word_translation": "WordDestination",
    }

    # Progressive stage 'finished' with translated_text=None
    desk.write_update_js(
        tsv_path=tsv_path,
        data_rows=data_rows,
        headers=headers,
        role_fields=role_fields,
        stage="finished",
        config=config,
        zid=session_zid,
    )

    updates_dir = env["results_dir"] / f"{tsv_path.stem}.updates"
    update_files = sorted(updates_dir.glob("*.js"))
    assert len(update_files) > 0

    latest_js = update_files[-1].read_text(encoding="utf-8")
    assert "window.receiveUpdate(" in latest_js

    payload_str = latest_js[len("if (typeof window.receiveUpdate === 'function') { window.receiveUpdate("):-4]
    payload = json.loads(payload_str)

    # The translatedText MUST be the clean sentence translation, NOT the padded string
    assert "This is the house." in payload["translatedText"]
    assert "Padded Before" not in payload["translatedText"]
    assert "Padded After" not in payload["translatedText"]


def test_render_flow_uses_clean_translation(mock_clean_context_env):
    """Verifies _run_render_flow_impl outputs clean translation in UI HTML and ignores context padding."""
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]

    adapter = desk.get_storage_adapter(config, resolved_paths)
    session_zid = "20260822190002"

    headers = [
        "Quotation", "WordSource", "WordDestination", "SentenceSource",
        "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"
    ]
    data_rows = [
        ["", "Buch", "book", "Vorkontext Das Buch Nachkontext", "ContextLeft The book ContextRight", "", "1", "1"]
    ]

    adapter.save_session(
        session_zid=session_zid,
        slug="test-book",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Das Buch.",
        headers=headers,
        data_rows=data_rows,
        sentences=[{
            "session_zid": session_zid,
            "sentence_index": 1,
            "sentence_source": "Das Buch.",
            "sentence_destination": "The book.",
            "sentence_destination2": "ContextLeft The book ContextRight",
        }],
        zid=session_zid,
    )

    tsv_path = env["results_dir"] / f"{session_zid}-test-book.de.tsv"

    with patch.object(desk, "run_progressive_worker_async") as mock_worker:
        html = desk._run_render_flow_impl(
            text="Das Buch.",
            language="de",
            zid=session_zid,
            text_mode="single",
            config=config,
            resolved_paths=resolved_paths,
            tsv_path=tsv_path,
        )

        # HTML translation box must contain clean sentence translation, NOT padded context
        assert "The book." in html
        assert "ContextLeft" not in html
        assert "ContextRight" not in html


def test_child_sentence_windows_isolate_clean_translation(mock_clean_context_env):
    """Verifies that child sessions store clean translation in sentence_destination and padded in sentence_destination2."""
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]

    sub_text = "Er ging nach Hause."
    sub_trans_clean = "He went home."
    sub_trans_padded = "ContextBefore He went home. ContextAfter"
    sub_zid = "20260822190003"
    sub_slug = "er-ging-nach-hause"

    headers = [
        "Quotation", "WordSource", "WordDestination", "SentenceSource",
        "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"
    ]
    sub_rows = [
        ["", "ging", "went", "ContextBefore Er ging nach Hause. ContextAfter", sub_trans_padded, "", "1", "1"]
    ]

    child_sentences = [{
        "session_zid": sub_zid,
        "sentence_index": 1,
        "sentence_source": sub_text,
        "sentence_destination": sub_trans_clean,
        "sentence_destination2": sub_trans_padded,
    }]

    adapter = desk.get_storage_adapter(config, resolved_paths)
    adapter.save_session(
        session_zid=sub_zid,
        slug=sub_slug,
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text=sub_text,
        headers=headers,
        data_rows=sub_rows,
        sentences=child_sentences,
        zid=sub_zid,
    )

    db_sents = adapter.db.get_sentences_by_session(sub_zid)
    assert len(db_sents) == 1
    assert db_sents[0]["sentence_destination"] == "He went home."
    assert db_sents[0]["sentence_destination2"] == "ContextBefore He went home. ContextAfter"

    # In SQLite session restoration, SentenceDestination holds clean 1:1 translation and SentenceDestination2 holds padded context
    restored = adapter.restore_session(sub_zid)
    dest1_idx = restored["headers"].index("SentenceDestination")
    dest2_idx = restored["headers"].index("SentenceDestination2")
    assert restored["data_rows"][0][dest1_idx] == "He went home."
    assert restored["data_rows"][0][dest2_idx] == "ContextBefore He went home. ContextAfter"


def test_single_mode_multi_sentence_unified_div_and_matches_write_update_js(mock_clean_context_env):
    """Verifies that multi-sentence single mode initial HTML produces a single unified <div> paragraph and matches write_update_js output without layout shifting."""
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]

    adapter = desk.get_storage_adapter(config, resolved_paths)
    session_zid = "20260825184501"

    headers = [
        "Quotation", "WordSource", "WordDestination", "SentenceSource",
        "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"
    ]
    data_rows = [
        ["", "Erste", "first", "Erster Satz.", "First sentence.", "", "1", "1"],
        ["", "Zweite", "second", "Zweiter Satz.", "Second sentence.", "", "2", "1"]
    ]

    adapter.save_session(
        session_zid=session_zid,
        slug="multi-sent",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Erster Satz. Zweiter Satz.",
        headers=headers,
        data_rows=data_rows,
        sentences=[
            {
                "session_zid": session_zid,
                "sentence_index": 1,
                "sentence_source": "Erster Satz.",
                "sentence_destination": "First sentence.",
                "sentence_destination2": "Padded First sentence.",
                "text_provenance": "cached:sqlite",
            },
            {
                "session_zid": session_zid,
                "sentence_index": 2,
                "sentence_source": "Zweiter Satz.",
                "sentence_destination": "Second sentence.",
                "sentence_destination2": "Padded Second sentence.",
                "text_provenance": "cached:sqlite",
            }
        ],
        zid=session_zid,
    )

    tsv_path = env["results_dir"] / f"{session_zid}-multi-sent.de.tsv"
    role_fields = {
        "sentence_destination": "SentenceDestination",
        "sentence_index": "SentenceSourceIndex",
        "lemma": "WordSource",
        "word_translation": "WordDestination",
    }

    # 1. Initial render HTML
    with patch.object(desk, "run_progressive_worker_async"):
        html = desk._run_render_flow_impl(
            text="Erster Satz. Zweiter Satz.",
            language="de",
            zid=session_zid,
            text_mode="single",
            config=config,
            resolved_paths=resolved_paths,
            tsv_path=tsv_path,
        )

    # Initial HTML #translation-container must contain a single unified <div> paragraph with active provenance
    expected_unified_html = '<div data-provenance="cached:sqlite" title="Loaded from session cache (SQLite)">First sentence. Second sentence.</div>'
    assert f'<div class="translation-text" id="translation-container">{expected_unified_html}</div>' in html
    assert "<div>First sentence.</div><div>Second sentence.</div>" not in html

    # 2. write_update_js output
    desk.write_update_js(
        tsv_path=tsv_path,
        data_rows=data_rows,
        headers=headers,
        role_fields=role_fields,
        stage="finished",
        config=config,
        zid=session_zid,
    )

    updates_dir = env["results_dir"] / f"{tsv_path.stem}.updates"
    update_files = sorted(updates_dir.glob("*.js"))
    assert len(update_files) > 0

    latest_js = update_files[-1].read_text(encoding="utf-8")
    payload_str = latest_js[len("if (typeof window.receiveUpdate === 'function') { window.receiveUpdate("):-4]
    payload = json.loads(payload_str)

    # write_update_js output sends clean plain text matching the content
    assert payload["translatedText"] == "First sentence. Second sentence."


def test_multi_mode_preserves_stacked_divs(mock_clean_context_env):
    """Verifies that multi text mode preserves line-by-line stacked <div> tags."""
    sentence_trans = {
        0: "First line.",
        1: "Second line."
    }
    html_single = desk.format_translated_html(sentence_trans, text_mode="single", text="First line. Second line.")
    assert html_single == "<div>First line. Second line.</div>"

    html_multi = desk.format_translated_html(sentence_trans, text_mode="multi", text="First line.\nSecond line.")
    assert html_multi == "<div>First line.</div><div>Second line.</div>"


def test_write_update_js_emits_text_translation_failure_signals(tmp_path):
    """Verifies that write_update_js serializes textTranslationStatus and textTranslationFailed."""
    tsv_path = tmp_path / "20260830143412-test.en.tsv"
    tsv_path.write_text("Quotation\tWordSource\tWordDestination\n", encoding="utf-8")

    js_path = desk.write_update_js(
        tsv_path=tsv_path,
        data_rows=[],
        headers=["Quotation", "WordSource", "WordDestination"],
        role_fields={"lemma": "WordSource", "word_translation": "WordDestination"},
        stage="translated_text",
        translated_text="",
        text_translation_status="failed",
        text_translation_failed=True,
        zid="20260830143412"
    )
    assert js_path.exists()
    content = js_path.read_text(encoding="utf-8")
    payload_str = content[len("if (typeof window.receiveUpdate === 'function') { window.receiveUpdate("):-4]
    payload = json.loads(payload_str)

    assert payload["stage"] == "translated_text"
    assert payload["textTranslationStatus"] == "failed"
    assert payload["textTranslationFailed"] is True


def test_write_update_js_omits_text_provenance_when_not_provided(tmp_path):
    """Task 1.2: write_update_js must omit textProvenance unless explicitly passed, avoiding cached:sqlite clobbering."""
    tsv_path = tmp_path / "20260830205231-test.en.tsv"
    tsv_path.write_text("Quotation\tWordSource\tWordDestination\tSentenceDestination\n", encoding="utf-8")

    js_path = desk.write_update_js(
        tsv_path=tsv_path,
        data_rows=[["", "apple", "яблоко", "The apple."]],
        headers=["Quotation", "WordSource", "WordDestination", "SentenceDestination"],
        role_fields={"lemma": "WordSource", "word_translation": "WordDestination", "sentence_destination": "SentenceDestination"},
        stage="finished",
        translated_text="The apple.",
        zid="20260830205231"
    )
    content = js_path.read_text(encoding="utf-8")
    payload_str = content[len("if (typeof window.receiveUpdate === 'function') { window.receiveUpdate("):-4]
    payload = json.loads(payload_str)

    assert "textProvenance" not in payload
    assert "text_provenance" not in payload


def test_progressive_worker_finished_preserves_live_text_provenance(mock_clean_context_env, monkeypatch):
    """The retained file-host worker carries real provider provenance to its output."""
    from types import SimpleNamespace
    from tests.controller_test_support import owned_configuration, translation_service, DeterministicTranslationHandler

    env = mock_clean_context_env
    session_zid = "20260830205231"
    captured_updates = []
    original = desk.safe_write_update_js

    def observe(t_path, rows, h, rf, **kw):
        captured_updates.append(kw)
        return original(t_path, rows, h, rf, **kw)

    owner = env['tmp_path'] / 'worker'
    owner.mkdir()
    with translation_service(DeterministicTranslationHandler) as translator:
        config, resolved_paths, _ = owned_configuration(owner, f'http://127.0.0.1:{translator.server_port}', 'sqlite')
        config.read_dict({
            'settings': {'anki_mapping_file': env['resolved_paths']['anki_mapping_file'], 'default_target_language': 'en'},
            'server': {'update_delivery': 'desktop_file'},
            'triggers': {'run_text_translation': 'auto', 'run_lemma_base_translation': 'auto',
                         'run_lemma_enrichment': 'manual'}})
        configuration = owner / 'config.ini'
        with configuration.open('w', encoding='utf-8') as stream:
            config.write(stream)
        tsv_path = resolved_paths['results_dir'] / f'{session_zid}-test.de.tsv'
        adapter = desk.get_storage_adapter(config, resolved_paths)
        adapter.save_session(session_zid=session_zid, slug='test', source_language='de', target_language='en',
            text_mode='single', source_raw_text='Die Katze schläft.',
            headers=['TokenOrder', 'WordSource', 'SentenceSourceIndex', 'SentenceSource', 'SentenceDestination', 'WordDestination'],
            data_rows=[['0', 'Katze', '1', 'Die Katze schläft.', '', '']])
        monkeypatch.setattr(desk, 'safe_write_update_js', observe)
        desk.cmd_progressive_worker(SimpleNamespace(zid=session_zid, tsv=str(tsv_path), config=str(configuration),
            language='de', target_lang='en', text_mode='single', skip_intellifiller=True))

    # Verify stage="finished" captured live text provenance
    expected_prov = f"live:{config.get('pipeline', 'text_base_provider', fallback='google')}"
    finished_updates = [u for u in captured_updates if u.get("stage") == "finished"]
    assert len(finished_updates) > 0
    assert finished_updates[-1].get("text_provenance") == expected_prov
    outputs = sorted(tsv_path.with_suffix('.updates').glob('*.js'))
    assert outputs
    payloads = [json.loads(path.read_text(encoding='utf-8').split('window.receiveUpdate(', 1)[1][:-4])
                for path in outputs]
    finished = next(payload for payload in reversed(payloads) if payload['stage'] == 'finished')
    assert finished['status'] == 'success' and finished['textProvenance'] == expected_prov
    cold = desk.SqliteStorageAdapter(config, resolved_paths)
    sentences = cold.db.get_sentences_by_session(session_zid)
    assert [(row['sentence_destination'], row['text_provenance']) for row in sentences] == [
        ('google: Die Katze schläft.', 'live:google')]
    assert cold.db.get_words_by_session(session_zid)[0]['word_destination'] == 'google: Katze'


def test_translation_container_word_span_zero_padding_and_window_tokenization(mock_clean_context_env):
    """Task 2.1 & 2.2: CSS #translation-container span.word must use padding: 0 and window.tokenizeTranslation is exposed."""
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]
    session_zid = "20260830205231"
    tsv_path = env["results_dir"] / f"{session_zid}-test.de.tsv"

    adapter = desk.get_storage_adapter(config, resolved_paths)
    adapter.save_session(
        session_zid=session_zid,
        slug="test",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Schuhcenter.de.",
        sentences=[{
            "session_zid": session_zid,
            "sentence_index": 1,
            "sentence_source": "Schuhcenter.de.",
            "sentence_destination": "Schuhcenter.de.",
        }],
        headers=["Quotation", "WordSource", "WordDestination", "SentenceDestination", "SentenceSourceIndex"],
        data_rows=[["", "Schuhcenter", "Schuhcenter", "Schuhcenter.de.", "1"]],
        comments=[],
        working_tsv_path=tsv_path,
        zid=session_zid,
    )

    with patch.object(desk, "run_progressive_worker_async"):
        html = desk._run_render_flow_impl(
            text="Schuhcenter.de.",
            language="de",
            zid=session_zid,
            text_mode="single",
            config=config,
            resolved_paths=resolved_paths,
            tsv_path=tsv_path,
        )

    # 1. Verify CSS rule #translation-container span.word uses padding: 0
    assert "#translation-container span.word" in html
    css_match = re.search(r'#translation-container\s+span\.word\s*\{([^}]+)\}', html)
    assert css_match is not None
    css_block = css_match.group(1)
    assert "padding: 0;" in css_block or "padding:0;" in css_block

    # 2. Verify window.tokenizeTranslation is exposed in client scripts
    assert "window.tokenizeTranslation = tokenizeTranslation" in html


def test_skeleton_loader_proportions_unified(mock_clean_context_env):
    """Task 3.1 & 3.2: Base .skeleton-loader and #translation-container .skeleton-loader share unified 1.6em height."""
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]
    session_zid = "20260830205231"
    tsv_path = env["results_dir"] / f"{session_zid}-test.de.tsv"

    adapter = desk.get_storage_adapter(config, resolved_paths)
    adapter.save_session(
        session_zid=session_zid,
        slug="test-skel",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Katze",
        sentences=[],
        headers=["Quotation", "WordSource", "WordDestination"],
        data_rows=[["", "Katze", ""]],
        comments=[],
        working_tsv_path=tsv_path,
        zid=session_zid,
    )

    with patch.object(desk, "run_progressive_worker_async"):
        html = desk._run_render_flow_impl(
            text="Katze",
            language="de",
            zid=session_zid,
            text_mode="single",
            config=config,
            resolved_paths=resolved_paths,
            tsv_path=tsv_path,
        )

    # 1. Base .skeleton-loader rule has min-height: 1.6em; height: 1.6em;
    base_match = re.search(r'\.skeleton-loader\s*\{([^}]+)\}', html)
    assert base_match is not None
    base_css = base_match.group(1)
    assert "min-height: 1.6em;" in base_css
    assert "height: 1.6em;" in base_css

    # 2. Text-container skeleton indicators inherit design system font-size-md and 1.6em metrics.
    tc_match = re.search(r'#translation-container\s+\.skeleton-loader\s*\{([^}]+)\}', html)
    assert tc_match is not None
    tc_css = tc_match.group(1)
    assert "min-height: 1.6em;" in tc_css
    assert "height: 1.6em;" in tc_css
    assert "font-size: var(--font-size-md, 16px);" in tc_css
    assert "line-height: 1.6;" in tc_css
    assert "max-width: 500px" not in tc_css
    assert "vertical-align: top;" in tc_css

    # 3. Table cell skeleton rule has height: 21px; min-height: 21px; vertical-align: top;
    cell_match = re.search(r'\.skeleton-loader\.kw-skeleton-cell[^{]*\{([^}]+)\}', html)
    assert cell_match is not None
    cell_css = cell_match.group(1)
    assert "height: 21px;" in cell_css
    assert "min-height: 21px;" in cell_css
    assert "vertical-align: top;" in cell_css


def test_regression_real_world_anki_mapping_multi_mode_isolation(tmp_path, monkeypatch):
    """Regression test: Verifies that when anki-mapping.ini maps SentenceDestination2=sentence_destination
    in [desk_columns], multi-mode sessions with anki_context_mode='single':
    1. Strictly bypass context padding (pad_sentences and pad_translated_sentences are never called).
    2. Render clean 1-to-1 line translations in #translation-container without sliding-window context fragments.
    3. Ensure cards[0]['translated_text'] contains clean line translations.
    """
    db_path = tmp_path / "test_reg_multi.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"

    # Exact desk_columns mapping from user's anki-mapping.ini
    mapping_content = """
[fields]
Quotation = 1
WordSource = 2
WordDestination = 6
SentenceSource = 10
SentenceDestination = 13
SentenceDestination2 = 16
SentenceSourceIndex = 81
DeskSelected = 84

[desk_columns]
SentenceSource = sentence_source
SentenceDestination2 = sentence_destination
SentenceSourceIndex = sentence_index
"""
    mapping_path.write_text(mapping_content, encoding="utf-8")

    config = configparser.ConfigParser()
    config.add_section("settings")
    config.set("settings", "storage_backend", "sqlite")
    config.set("settings", "anki_context_mode", "single")
    config.set("settings", "anki_context_words_before", "5")
    config.set("settings", "anki_context_words_after", "5")
    config.set("settings", "anki_translated_context_words_before", "5")
    config.set("settings", "anki_translated_context_words_after", "5")
    config.set("settings", "normalize_bracket_spacing", "true")
    config.set("settings", "default_language", "de")
    config.set("settings", "default_target_language", "en")

    config.add_section("sentences_mode")
    config.set("sentences_mode", "enabled", "true")
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("sentences_mode", "spawn_order", "normal")

    config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))

    config.add_section("pipeline")
    config.set("pipeline", "text_base_provider", "google")
    config.set("pipeline", "lemma_base_provider", "google")

    config.add_section("triggers")
    config.set("triggers", "run_text_translation", "auto")
    config.set("triggers", "run_lemma_base_translation", "auto")
    config.set("triggers", "run_lemma_enrichment", "auto")

    config.add_section("languages")
    config.set("languages", "de_prompt", "german")
    config.set("languages", "en_prompt", "english")

    resolved_paths = {
        "anki_mapping_file": str(mapping_path),
        "results_dir": str(results_dir),
        "sqlite_db_path": str(db_path),
        "kardenwort_workspace": tmp_path,
    }

    from kardenwort_db import KardenwortDB
    KardenwortDB(db_path=db_path).run_migrations()
    adapter = desk.get_storage_adapter(config, resolved_paths)

    # Test both German and English inputs
    for lang, text, sents_clean in [
        ("de", "# Kapitel\nEr ging nach Hause.\nSie las ein Buch.", ["# Kapitel", "He went home.", "She read a book."]),
        ("en", "# Chapter\nHe went home.\nShe read a book.", ["# Chapter", "Он пошел домой.", "Она читала книгу."])
    ]:
        zid = {'de': '20261006120000', 'en': '20261006120001'}[lang]
        tsv_path = results_dir / f"{zid}-reg.{lang}.tsv"

        pad_calls = []
        def mock_pad_trans(arr, *args, **kwargs):
            pad_calls.append(list(arr))
            return [f"PaddedBefore {x} PaddedAfter" for x in arr]
        monkeypatch.setattr(desk, "pad_translated_sentences", mock_pad_trans)
        monkeypatch.setattr(desk, "run_progressive_worker_async", lambda *args, **kwargs: None)

        # Seed session in SQLite with clean sentence_destination and padded sentence_destination2
        adapter.save_session(
            session_zid=zid,
            slug=f"reg-{lang}",
            source_language=lang,
            target_language="en" if lang == "de" else "ru",
            text_mode="multi",
            source_raw_text=text,
            headers=["Quotation", "WordSource", "WordDestination", "SentenceSource", "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"],
            data_rows=[
                ["", "word1", "trans1", "Sentence 1", sents_clean[1], f"PaddedContext {sents_clean[1]} PaddedContext", "2", "1"],
                ["", "word2", "trans2", "Sentence 2", sents_clean[2], f"PaddedContext {sents_clean[2]} PaddedContext", "3", "1"],
            ],
            sentences=[
                {"session_zid": zid, "sentence_index": 1, "sentence_source": text.splitlines()[0], "sentence_destination": sents_clean[0], "sentence_destination2": sents_clean[0]},
                {"session_zid": zid, "sentence_index": 2, "sentence_source": text.splitlines()[1], "sentence_destination": sents_clean[1], "sentence_destination2": f"PaddedContext {sents_clean[1]} PaddedContext"},
                {"session_zid": zid, "sentence_index": 3, "sentence_source": text.splitlines()[2], "sentence_destination": sents_clean[2], "sentence_destination2": f"PaddedContext {sents_clean[2]} PaddedContext"},
            ],
            zid=zid,
        )

        html = desk._run_render_flow_impl(
            text=text,
            language=lang,
            zid=zid,
            text_mode="multi",
            config=config,
            resolved_paths=resolved_paths,
            tsv_path=tsv_path,
        )

        # 1. Padding must NOT be invoked
        assert len(pad_calls) == 0

        # 2. #translation-container must NOT contain 'PaddedContext'
        assert "PaddedContext" not in html
        assert sents_clean[1] in html
        assert sents_clean[2] in html

        # 3. Check cards JSON
        cards_match = re.search(r'<script id="sentence-cards" type="application/json">\s*(\[.*?\])\s*</script>', html, re.DOTALL)
        if cards_match:
            cards = json.loads(cards_match.group(1))
            master_card_trans = cards[0].get("translated_text", "")
            assert "PaddedContext" not in master_card_trans
            assert sents_clean[1] in master_card_trans
            assert sents_clean[2] in master_card_trans


def test_regression_real_world_anki_mapping_single_mode_isolation(tmp_path, monkeypatch):
    """Regression test: Verifies that when anki-mapping.ini maps SentenceDestination2=sentence_destination,
    single-mode sessions with anki_context_mode='single':
    1. Renders a single continuous paragraph without sliding-window duplicates in #translation-container.
    2. Keeps padded context strictly in sentence_destination2 in the database for Anki export, never leaking into UI.
    """
    db_path = tmp_path / "test_reg_single.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"

    mapping_content = """
[fields]
Quotation = 1
WordSource = 2
WordDestination = 6
SentenceSource = 10
SentenceDestination = 13
SentenceDestination2 = 16
SentenceSourceIndex = 81
DeskSelected = 84

[desk_columns]
SentenceSource = sentence_source
SentenceDestination2 = sentence_destination
SentenceSourceIndex = sentence_index
"""
    mapping_path.write_text(mapping_content, encoding="utf-8")

    config = configparser.ConfigParser()
    config.add_section("settings")
    config.set("settings", "storage_backend", "sqlite")
    config.set("settings", "anki_context_mode", "single")
    config.set("settings", "anki_context_words_before", "5")
    config.set("settings", "anki_context_words_after", "5")
    config.set("settings", "anki_translated_context_words_before", "5")
    config.set("settings", "anki_translated_context_words_after", "5")
    config.set("settings", "normalize_bracket_spacing", "true")
    config.set("settings", "default_language", "de")
    config.set("settings", "default_target_language", "en")

    config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))

    config.add_section("pipeline")
    config.set("pipeline", "text_base_provider", "google")
    config.set("pipeline", "lemma_base_provider", "google")

    config.add_section("triggers")
    config.set("triggers", "run_text_translation", "auto")
    config.set("triggers", "run_lemma_base_translation", "auto")
    config.set("triggers", "run_lemma_enrichment", "auto")

    resolved_paths = {
        "anki_mapping_file": str(mapping_path),
        "results_dir": str(results_dir),
        "sqlite_db_path": str(db_path),
        "kardenwort_workspace": tmp_path,
    }

    from kardenwort_db import KardenwortDB
    KardenwortDB(db_path=db_path).run_migrations()
    adapter = desk.get_storage_adapter(config, resolved_paths)

    zid = "20261006120002"
    tsv_path = results_dir / f"{zid}-reg-single.de.tsv"
    text = "Erster Satz. Zweiter Satz."

    adapter.save_session(
        session_zid=zid,
        slug="reg-single-de",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text=text,
        headers=["Quotation", "WordSource", "WordDestination", "SentenceSource", "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"],
        data_rows=[
            ["", "Erste", "first", "Erster Satz.", "First sentence.", "MarginLeft First sentence. MarginRight", "1", "1"],
            ["", "Zweite", "second", "Zweiter Satz.", "Second sentence.", "MarginLeft Second sentence. MarginRight", "2", "1"],
        ],
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Erster Satz.", "sentence_destination": "First sentence.", "sentence_destination2": "MarginLeft First sentence. MarginRight"},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Zweiter Satz.", "sentence_destination": "Second sentence.", "sentence_destination2": "MarginLeft Second sentence. MarginRight"},
        ],
        zid=zid,
    )

    monkeypatch.setattr(desk, "run_progressive_worker_async", lambda *args, **kwargs: None)

    html = desk._run_render_flow_impl(
        text=text,
        language="de",
        zid=zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=tsv_path,
    )

    # 1. UI #translation-container must contain the clean unified continuous paragraph
    assert "MarginLeft" not in html
    assert "MarginRight" not in html
    assert "First sentence. Second sentence." in html

    # 2. Database sentences table retains the context-padded SentenceDestination2 for Anki flashcards
    db_sents = adapter.db.get_sentences_by_session(zid)
    assert len(db_sents) == 2
    assert db_sents[0]["sentence_destination"] == "First sentence."
    assert db_sents[0]["sentence_destination2"] == "MarginLeft First sentence. MarginRight"
    assert db_sents[1]["sentence_destination"] == "Second sentence."
    assert db_sents[1]["sentence_destination2"] == "MarginLeft Second sentence. MarginRight"


def test_render_flow_sanitizes_failed_and_error_sentinels(mock_clean_context_env, monkeypatch):
    """
    Verifies that tabular cells and translation container suppress [FAILED]
    and [Error...] sentinels completely across render flow.
    """
    env = mock_clean_context_env
    config = env["config"]
    resolved_paths = env["resolved_paths"]
    results_dir = env["results_dir"]
    adapter = desk.get_storage_adapter(config, resolved_paths)
    zid = "20261019223000"
    tsv_path = results_dir / f"{zid}-test.de.tsv"
    text = "Haus Baum"

    adapter.save_session(
        session_zid=zid,
        slug="test-sentinel",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text=text,
        headers=["Quotation", "WordSource", "WordDestination", "SentenceSource", "SentenceDestination", "SentenceDestination2", "SentenceSourceIndex", "DeskSelected"],
        data_rows=[
            ["", "Haus", "[FAILED]", "Das Haus.", "[FAILED]", "", "1", "1"],
            ["", "Baum", "[Error: timeout]", "Der Baum.", "[Error: connection refused]", "", "2", "1"],
        ],
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "[FAILED]"},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Der Baum.", "sentence_destination": "[Error: connection refused]"},
        ],
        zid=zid,
    )

    monkeypatch.setattr(desk, "run_progressive_worker_async", lambda *args, **kwargs: None)

    html = desk._run_render_flow_impl(
        text=text,
        language="de",
        zid=zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=tsv_path,
    )

    # Neither [FAILED] nor [Error should appear in rendered translation container, lemma table, or data payload
    tc_match = re.search(r'<div class="translation-text" id="translation-container">([\s\S]*?)</div>\s*</div>', html)
    table_match = re.search(r'<table id="lemma-table"[\s\S]*?</table>', html)
    assert tc_match is not None
    assert table_match is not None
    assert "[FAILED]" not in tc_match.group(1)
    assert "[Error" not in tc_match.group(1)
    assert "[FAILED]" not in table_match.group(0)
    assert "[Error" not in table_match.group(0)

    bootstrap_match = re.search(r'<script id="kardenwort-bootstrap" type="application/json">\s*([\s\S]*?)\s*</script>', html)
    if bootstrap_match:
        payload = json.loads(bootstrap_match.group(1))
        assert "[FAILED]" not in json.dumps(payload.get("data_rows", []))
        assert "[Error" not in json.dumps(payload.get("data_rows", []))
        assert "[FAILED]" not in str(payload.get("sentence_translation", ""))
        assert "[Error" not in str(payload.get("sentence_translation", ""))
