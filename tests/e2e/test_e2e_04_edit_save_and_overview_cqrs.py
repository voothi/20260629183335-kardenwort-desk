"""E2E-04 (UC-04): Inline cell editing, single-row SQLite save, Overview CQRS rollup, and cold reload."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_04_smoke_inline_edit_save_overview_cqrs_and_reload(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-04 golden path: inline edit -> Save -> singular SQLite write -> Overview CQRS rollup -> reload."""
    zid = e2e_world.seed_two_sentence_session("20261215060401", repeated_lemma=True)
    e2e_world.open_desk(e2e_page, zid)

    # Sentence 1 is active by default; edit Haus translation cleanly.
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()

    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("особняк")
    e2e_page.keyboard.press("Enter")

    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()

    # Verify real SQLite holds strictly singular strings per sentence with zero comma bleed.
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["word_destination"] for w in words] == ["особняк", "здание"]
    assert all("," not in (w["word_destination"] or "") for w in words)

    # Switch to Overview: read-only CQRS rollup projects both meanings without mutating SQLite.
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    overview_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    expect(overview_cell).to_contain_text("особняк")
    expect(overview_cell).to_contain_text("здание")

    # Cold reload preserves singular SQLite rows and updated Sentence 1 display (view-only switch, no extra Save).
    with e2e_world.expect_client_view_commit(e2e_page, session_zid=zid, expected_active_card=2, forbid_edit_save=True):
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("особняк")
    words_after = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["word_destination"] for w in words_after] == ["особняк", "здание"]


def test_e2e_04_escape_cancels_edit_and_ctrl_s_saves(e2e_world: E2EWorld, e2e_page) -> None:
    """Escape cancels active inline edit without marking dirty; Ctrl+S commits directly to SQLite."""
    zid = e2e_world.seed_two_sentence_session("20261215060402")
    e2e_world.open_desk(e2e_page, zid)

    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("discard-me")
    e2e_page.keyboard.press("Escape")
    expect(trans_cell).to_have_text("дом")
    expect(save_btn).to_be_disabled()

    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    editor.fill("изба")
    e2e_page.keyboard.press("Enter")
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        e2e_page.keyboard.press("Control+s")
    expect(save_btn).to_be_disabled()
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert words[0]["word_destination"] == "изба"
    assert words[1]["word_destination"] == "дерево"
