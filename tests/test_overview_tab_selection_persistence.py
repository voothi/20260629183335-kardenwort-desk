import pytest
import json
import re
from pathlib import Path
import kardenwort_desk
from kardenwort_db import KardenwortDB
from tests.render_test_support import seed_render_tsv


def manual_render_inputs(config):
    config.read_dict({'triggers': {'run_text_translation': 'manual',
        'run_lemma_base_translation': 'manual', 'run_lemma_enrichment': 'manual'},
        'audio': {'lmb_play': 'false', 'rmb_play': 'false'}})


def test_overview_tab_selection_and_f5_restoration(page, tmp_path):
    """
    Task 4.1: End-to-end test verifying Tab 1 row selection, saving via delta API,
    and restoration upon reload / F5.
    """
    db_path = tmp_path / "test_tab1_persist.db"
    KardenwortDB(db_path=db_path).run_migrations()

    config, resolved_paths, _, _ = kardenwort_desk.load_config()
    manual_render_inputs(config)
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("sentences_mode", "enabled", "true")
    config.set("sentences_mode", "spawn_order", "normal")
    if not config.has_section("storage"):
        config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    resolved_paths["sqlite_db_path"] = str(db_path)

    unique_zid = "20260907043001"
    text = "The quick brown fox. Jumps over the lazy dog."
    tsv_file = tmp_path / f"{unique_zid}.en.tsv"
    tsv_file.write_text(
        "Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tDeskSelected\tTokenOrder\n"
        "The\tthe\t\t1\t0\t0\n"
        "quick\tquick\t\t1\t0\t1\n"
        "fox\tfox\t\t1\t0\t2\n"
        "Jumps\tjump\t\t2\t0\t3\n"
        "dog\tdog\t\t2\t0\t4\n",
        encoding="utf-8"
    )

    adapter = kardenwort_desk.get_storage_adapter(config, resolved_paths)
    adapter.save_session(
        session_zid=unique_zid,
        slug="test-overview-persist",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text=text,
        headers=["Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "DeskSelected", "TokenOrder"],
        data_rows=[
            ["The", "the", "The", "1", "0", "0"],
            ["quick", "quick", "quick", "1", "0", "1"],
            ["fox", "fox", "fox", "1", "0", "2"],
            ["Jumps", "jump", "jump", "2", "0", "3"],
            ["dog", "dog", "dog", "2", "0", "4"],
        ],
        zid=unique_zid,
    )

    # 1. Initial render - Tab 1 has no selections
    html1 = kardenwort_desk.run_render_flow(
        text=text,
        language="en",
        zid=unique_zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=str(tsv_file),
        spawn_children=False,
        return_children=False,
        seq_num=1
    )

    cards_match = re.search(r'<script id="sentence-cards" type="application/json">\s*([\s\S]*?)\s*</script>', html1)
    assert cards_match is not None
    cards1 = json.loads(cards_match.group(1))
    assert cards1[0]["selected_ids"] == []

    # 2. Simulate selecting row 0 on Tab 1 (sentence_idx = 0) and saving via delta update
    ok = adapter.update_word_selection(unique_zid, sentence_idx=0, token_order=0, selected=1)
    assert ok is True
    assert adapter.get_overview_selections(unique_zid) == {0}

    # 3. Simulate reload (F5) - render flow queries adapter for saved overview selections
    html2 = kardenwort_desk.run_render_flow(
        text=text,
        language="en",
        zid=unique_zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=str(tsv_file),
        spawn_children=False,
        return_children=False,
        seq_num=1
    )

    cards_match2 = re.search(r'<script id="sentence-cards" type="application/json">\s*([\s\S]*?)\s*</script>', html2)
    assert cards_match2 is not None
    cards2 = json.loads(cards_match2.group(1))

    # Tab 1 master_card MUST restore selected_ids with row 0, while child cards stay unselected
    assert "0" in cards2[0]["selected_ids"]
    assert cards2[0]["words"][0]["selected"] == "1"
    assert "selected" in cards2[0]["words"][0]["highlight_class"]
    assert cards2[1]["selected_ids"] == []
    assert all(w["selected"] == "0" for w in cards2[1]["words"])

    # 4. Verify in Playwright DOM that row 0 renders as selected
    page.set_content(html2)
    page.wait_for_selector("#lemma-table")
    row0 = page.locator('#lemma-table tbody tr[data-token-order="0"]')
    assert row0.get_attribute("data-selected") == "1"
    assert "kw-row-selected" in (row0.get_attribute("class") or "")


def test_bidirectional_overview_child_isolation(page, tmp_path):
    """
    Overview (overview_selections) and child sentence tabs (words.selected) remain
    strictly isolated in both directions during container rendering and SQLite writes.
    """
    db_path = tmp_path / "test_tab_iso.db"
    KardenwortDB(db_path=db_path).run_migrations()

    config, resolved_paths, _, _ = kardenwort_desk.load_config()
    manual_render_inputs(config)
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("sentences_mode", "enabled", "true")
    config.set("sentences_mode", "spawn_order", "normal")
    if not config.has_section("storage"):
        config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    resolved_paths["sqlite_db_path"] = str(db_path)

    unique_zid = "20260907043002"
    text = "First sentence here. Second sentence follows."
    tsv_file = tmp_path / f"{unique_zid}.en.tsv"
    tsv_file.write_text(
        "Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tDeskSelected\tTokenOrder\n"
        "First\tfirst\t\t1\t0\t0\n"
        "here\there\t\t1\t0\t1\n"
        "Second\tsecond\t\t2\t0\t2\n"
        "follows\tfollow\t\t2\t0\t3\n",
        encoding="utf-8"
    )

    adapter = kardenwort_desk.get_storage_adapter(config, resolved_paths)
    adapter.save_session(
        session_zid=unique_zid,
        slug="test-isolation",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text=text,
        headers=["Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "DeskSelected", "TokenOrder"],
        data_rows=[
            ["First", "first", "First", "1", "0", "0"],
            ["here", "here", "here", "1", "0", "1"],
            ["Second", "second", "Second", "2", "0", "2"],
            ["follows", "follow", "follows", "2", "0", "3"],
        ],
        zid=unique_zid,
    )

    # Select token 0 on Tab 1 (sentence_idx = 0)
    adapter.update_word_selection(unique_zid, sentence_idx=0, token_order=0, selected=1)

    # Select token 2 on Tab 3 (Sentence 2, sentence_idx = 2)
    adapter.update_word_selection(unique_zid, sentence_idx=2, token_order=2, selected=1)

    # Render container view
    html = kardenwort_desk.run_render_flow(
        text=text,
        language="en",
        zid=unique_zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=str(tsv_file),
        spawn_children=False,
        return_children=False,
        seq_num=1
    )

    cards_match = re.search(r'<script id="sentence-cards" type="application/json">\s*([\s\S]*?)\s*</script>', html)
    assert cards_match is not None
    cards = json.loads(cards_match.group(1))

    # Under global frequency sorting across the container, 'first' (token 0) is row_id '0'
    # and 'second' (token 2, sentence 2) ranks above 'here' (token 1, sentence 1) at row_id '1'.
    overview_by_token = {str(w["token_order"]): str(w["row_id"]) for w in cards[0]["words"]}
    first_row_id = overview_by_token["0"]
    second_row_id = overview_by_token["2"]
    assert first_row_id == "0"
    assert second_row_id == "1"

    # Tab 1 Overview includes ONLY overview_selections (token 0), never child selections (token 2).
    assert cards[0]["selected_ids"] == [first_row_id]

    # Sentence 1 retains zero selections because Overview selection does not bleed into child tabs.
    assert cards[1]["selected_ids"] == []

    # Tab 3 (Sentence 2, sentence_idx=2) has token 2 selected, and NOT token 0.
    assert cards[2]["selected_ids"] == [second_row_id]

    # Database words.selected and overview_selections remain strictly disjoint.
    words = adapter.db.get_words_by_session(unique_zid)
    sent_words_selected = {w["token_order"]: w["selected"] for w in words}
    assert sent_words_selected[0] == 0
    assert sent_words_selected[2] == 1
    assert adapter.get_overview_selections(unique_zid) == {0}


def test_ctrl_s_single_execution_and_clean_hotkey(page, tmp_path):
    """
    Task 4.3: Test verifying single-execution Ctrl+S hotkey behavior without
    duplicate keydown events or spurious secondary notifications.
    """
    config, resolved_paths, _, _ = kardenwort_desk.load_config()
    manual_render_inputs(config)
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("sentences_mode", "enabled", "true")

    unique_zid = "20260907043003"
    text = "Alpha beta gamma."
    tsv_file = tmp_path / f"{unique_zid}.en.tsv"
    tsv_file.write_text(
        "Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tDeskSelected\n"
        "Alpha\talpha\t\t1\t0\n",
        encoding="utf-8"
    )

    seed_render_tsv(config, resolved_paths, tsv_file, unique_zid, text, 'en')
    html = kardenwort_desk.run_render_flow(
        text=text,
        language="en",
        zid=unique_zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=str(tsv_file),
        spawn_children=False,
        return_children=False,
        seq_num=1
    )

    page.set_content(html)
    page.wait_for_selector("#lemma-table")

    # Count how many times onSaveClick is invoked on Ctrl+S
    invocations = page.evaluate("""
        () => {
            let count = 0;
            const origSave = window.onSaveClick;
            window.onSaveClick = function() {
                count++;
                if (origSave) origSave.apply(this, arguments);
            };
            window.__getSaveCount = () => count;
        }
    """)

    # Press Ctrl+S
    page.keyboard.press("Control+s")

    save_count = page.evaluate("() => window.__getSaveCount()")
    assert save_count == 1, f"Ctrl+S must trigger onSaveClick exactly once, got {save_count}"


def test_anki_card_generation_integrity_preserved(tmp_path):
    """
    Task 4.4: Verify Anki card generation, restore_session, and wordfill integrity
    remain unaffected by overview_selections persistence.
    """
    db_path = tmp_path / "test_anki_integrity.db"
    KardenwortDB(db_path=db_path).run_migrations()

    config, resolved_paths, _, _ = kardenwort_desk.load_config()
    if not config.has_section("storage"):
        config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    resolved_paths["sqlite_db_path"] = str(db_path)

    adapter = kardenwort_desk.get_storage_adapter(config, resolved_paths)
    session_zid = "20260907043004"

    headers = ["Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "DeskSelected", "TokenOrder"]
    data_rows = [
        ["one", "one", "один", "1", "1", "0"],
        ["two", "two", "два", "1", "0", "1"],
        ["three", "three", "три", "2", "1", "2"],
    ]
    adapter.save_session(
        session_zid=session_zid,
        slug="test-anki",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text="One two. Three.",
        headers=headers,
        data_rows=data_rows,
        zid=session_zid,
    )

    # Persist overview selections (token 0 already selected in words, token 1 selected only in overview_selections)
    adapter.update_word_selection(session_zid, sentence_idx=0, token_order=0, selected=1)
    adapter.update_word_selection(session_zid, sentence_idx=0, token_order=1, selected=1)
    assert adapter.get_overview_selections(session_zid) == {0, 1}

    # Default restore_session keeps child words.selected disjoint from overview_selections
    restored_child = adapter.restore_session(session_zid)
    assert len(restored_child["data_rows"]) == 3
    assert len(restored_child["words"]) == 3
    child_headers = restored_child["headers"]
    child_sel_idx = child_headers.index("DeskSelected")
    child_quot_idx = child_headers.index("Quotation")
    selected_child = [r for r in restored_child["data_rows"] if str(r[child_sel_idx]).strip() in ("1", "true")]
    assert [r[child_quot_idx] for r in selected_child] == ["one", "three"]

    # restore_session(..., include_overview_selections=True) overlays overview_selections for project synthesis
    restored = adapter.restore_session(session_zid, include_overview_selections=True)
    assert len(restored["data_rows"]) == 3
    assert len(restored["words"]) == 3

    rest_headers = restored["headers"]
    sel_idx = rest_headers.index("DeskSelected")
    quot_idx = rest_headers.index("Quotation")
    selected_for_anki = [r for r in restored["data_rows"] if str(r[sel_idx]).strip() in ("1", "true")]
    assert len(selected_for_anki) == 3
    assert selected_for_anki[0][quot_idx] == "one"
    assert selected_for_anki[1][quot_idx] == "two"
    assert selected_for_anki[2][quot_idx] == "three"


def test_render_time_token_recovery_does_not_inherit_overview_selections(tmp_path):
    """Child cards recovering rows from overview_word_objs must not inherit Overview selected='1'."""
    db_path = tmp_path / "test_recovery_iso.db"
    KardenwortDB(db_path=db_path).run_migrations()

    config, resolved_paths, _, _ = kardenwort_desk.load_config()
    manual_render_inputs(config)
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("sentences_mode", "enabled", "true")
    config.set("sentences_mode", "spawn_order", "normal")
    if not config.has_section("storage"):
        config.add_section("storage")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    resolved_paths["sqlite_db_path"] = str(db_path)

    unique_zid = "20260907043005"
    text = "Alpha beta. Alpha gamma."
    tsv_file = tmp_path / f"{unique_zid}.en.tsv"
    tsv_file.write_text(
        "Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tDeskSelected\tTokenOrder\n"
        "Alpha\talpha\talpha\t1\t0\t0\n"
        "beta\tbeta\tbeta\t1\t0\t1\n",
        encoding="utf-8",
    )

    adapter = kardenwort_desk.get_storage_adapter(config, resolved_paths)
    adapter.save_session(
        session_zid=unique_zid,
        slug="test-recovery-iso",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text=text,
        headers=["Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "DeskSelected", "TokenOrder"],
        data_rows=[
            ["Alpha", "alpha", "alpha", "1", "0", "0"],
            ["beta", "beta", "beta", "1", "0", "1"],
        ],
        zid=unique_zid,
    )
    adapter.update_word_selection(unique_zid, sentence_idx=0, token_order=0, selected=1)

    html = kardenwort_desk.run_render_flow(
        text=text,
        language="en",
        zid=unique_zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        tsv_path=str(tsv_file),
        spawn_children=False,
        return_children=False,
        seq_num=1,
    )
    cards_match = re.search(r'<script id="sentence-cards" type="application/json">\s*([\s\S]*?)\s*</script>', html)
    assert cards_match is not None
    cards = json.loads(cards_match.group(1))
    alpha_ov = next(w for w in cards[0]["words"] if str(w["token_order"]) == "0")
    assert alpha_ov["selected"] == "1"
    assert alpha_ov["row_id"] in cards[0]["selected_ids"]
    # Sentence 2 recovered 'alpha' from overview_word_objs because data_rows lacked SentenceSourceIndex=2.
    assert cards[2]["words"]
    assert cards[2]["selected_ids"] == []
    assert all(w["selected"] == "0" for w in cards[2]["words"])
    assert all('data-selected="0"' in w["row_html"] for w in cards[2]["words"])
    assert all("kw-row-selected" not in w["highlight_class"] for w in cards[2]["words"])

