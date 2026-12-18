"""E2E-07 (UC-07): Row deletion, deterministic Undo, and independent multi-window active-card reloads."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_07_smoke_delete_save_undo_restores_row_and_selection(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-07 golden path: delete selected row -> Save -> Ctrl+Z Undo -> Save -> survives reload."""
    zid = e2e_world.seed_two_sentence_session("20261215060701")
    e2e_world.open_desk(e2e_page, zid)

    haus_token = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first
    haus_token.click()
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(row0).to_have_attribute("data-selected", "1")
    e2e_world.flush_state(e2e_page)

    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(row0).to_be_hidden()
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    expect(save_btn).to_be_enabled()

    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    e2e_world.flush_state(e2e_page)
    assert [w["lemma"] for w in e2e_world.get_words(zid)] == ["Baum"]

    # Ctrl+Z restores deleted row cleanly; saving persists restoration to SQLite.
    e2e_page.keyboard.press("Control+z")
    expect(row0).to_be_visible()
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    e2e_world.flush_state(e2e_page)

    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["lemma"] for w in words] == ["Haus", "Baum"]

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Haus")


def test_e2e_07_two_independent_windows_preserve_separate_active_tabs_across_reloads(
    e2e_world: E2EWorld,
) -> None:
    """Two independent browser windows maintain separate active cards across cold reloads."""
    zid = e2e_world.seed_two_sentence_session("20261215060702")
    _, win1, _ = e2e_world.open_window()
    _, win2, _ = e2e_world.open_window()

    e2e_world.open_desk(win1, zid)
    e2e_world.open_desk(win2, zid)

    # Window 1 focuses Overview (seq 1); Window 2 focuses Sentence 2 (seq 3).
    win1.get_by_test_id("kw-tab-chip-1").click()
    expect(win1.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")
    win2.get_by_test_id("kw-tab-chip-3").click()
    expect(win2.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")

    e2e_world.flush_state(win1)
    e2e_world.flush_state(win2)

    e2e_world.reload_desk(win1)
    e2e_world.reload_desk(win2)

    expect(win1.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")
    expect(win2.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")
