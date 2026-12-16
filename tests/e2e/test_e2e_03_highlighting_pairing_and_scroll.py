"""E2E-03 (UC-03): Bidirectional highlighting, separable verbs, compound sub-tokens, flip, filter, zero reflow."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


def _token_boxes(page) -> list[dict[str, float]]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('[data-testid="kw-source-token"]'))
        .filter(el => el.offsetParent !== null)
        .map(el => {
            const r = el.getBoundingClientRect();
            return { x: r.x, y: r.y, width: r.width, height: r.height };
        })"""
    )


@pytest.mark.smoke
def test_e2e_03_smoke_click_same_lemma_rmb_flip_filter_and_zero_reflow(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-03 golden path: click select, same-lemma highlight, RMB flip, Selected filter, zero reflow."""
    text = "Haus und Haus und Baum."
    rows = [
        ["0", "Haus", "Haus", "Haus", "дом", "/haʊs/", "Noun|Sg", "n.", "n", "1", text, "Дом и дом и дерево.", "0"],
        ["4", "Baum", "Baum", "Baum", "дерево", "/baʊm/", "Noun|Sg", "n.", "m", "1", text, "Дом и дом и дерево.", "0"],
    ]
    zid = e2e_world.seed_session("20261215060301", text, rows, text_mode="single")
    e2e_world.open_desk(e2e_page, zid)

    boxes_before = _token_boxes(e2e_page)
    scroll_before = e2e_page.evaluate("() => window.scrollY")
    assert len(boxes_before) >= 3

    haus_tokens = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]')
    assert haus_tokens.count() == 2

    # LMB click selects row 0 with strictly zero subpixel reflow and stationary scroll.
    haus_tokens.first.click()
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row1 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="1"]')
    expect(row0).to_have_attribute("data-selected", "1")
    expect(row1).to_have_attribute("data-selected", "0")

    boxes_after = _token_boxes(e2e_page)
    assert len(boxes_before) == len(boxes_after)
    for before, after in zip(boxes_before, boxes_after):
        assert abs(after["x"] - before["x"]) < 0.5
        assert abs(after["y"] - before["y"]) < 0.5
        assert abs(after["width"] - before["width"]) < 0.5
        assert abs(after["height"] - before["height"]) < 0.5
    assert e2e_page.evaluate("() => window.scrollY") == scroll_before

    # Same-lemma toggle highlights sibling occurrence of Haus with muted peer class only.
    e2e_page.get_by_test_id("kw-btn-same-lemma").click()
    haus_tokens.first.hover()
    sibling_cls = haus_tokens.nth(1).get_attribute("class") or ""
    assert "lemma-peer-highlight" in sibling_cls
    assert "highlight-orange-active" not in sibling_cls

    # RMB flips source word inline to translation and second RMB restores original.
    haus_tokens.first.click(button="right")
    expect(e2e_page.get_by_test_id("kw-source-container")).to_contain_text("дом")
    haus_tokens.first.click(button="right")
    expect(e2e_page.get_by_test_id("kw-source-container")).to_contain_text("Haus")

    # Selected-only filter hides unselected Baum row, and clearing selection shows empty notice.
    e2e_page.get_by_test_id("kw-btn-filter-selected").click()
    expect(row1).to_have_attribute("data-filter-hidden", "1")
    row0.click()
    expect(e2e_page.get_by_test_id("kw-empty-selection-row")).to_be_visible()
    e2e_page.get_by_test_id("kw-btn-empty-clear-filter").click()
    expect(e2e_page.get_by_test_id("kw-empty-selection-row")).to_have_count(0)


def test_e2e_03_separable_verb_purple_anchor_and_compound_subtoken_isolation(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Separable verb renders purple anchor; compound sub-tokens isolate selection; Hand Tool zero reflow."""
    text = "Er fängt heute camelCase an."
    rows = [
        ["1", "fängt an", "fängt an", "anfangen", "начинать", "", "", "v.", "", "1", text, "Он начинает сегодня.", "0"],
        ["3", "camelCase", "camelCase", "camel", "верблюд", "", "", "n.", "", "1", text, "Он начинает сегодня.", "0"],
        ["4", "camelCase", "camelCase", "case", "случай", "", "", "n.", "", "1", text, "Он начинает сегодня.", "0"],
    ]
    zid = e2e_world.seed_session("20261215060302", text, rows, text_mode="single")
    e2e_world.open_desk(e2e_page, zid)

    faengt_tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="fängt"]').first
    expect(faengt_tok).to_be_visible()
    assert "highlight-purple" in (faengt_tok.get_attribute("class") or "")

    camel_tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="camel"]').first
    case_tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="case"]').first
    expect(camel_tok).to_be_visible()
    expect(case_tok).to_be_visible()

    camel_tok.click()
    camel_row = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="1"]')
    case_row = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="2"]')
    expect(camel_row).to_have_attribute("data-selected", "1")
    expect(case_row).to_have_attribute("data-selected", "0")

    boxes_before = _token_boxes(e2e_page)
    hand_btn = e2e_page.get_by_test_id("kw-btn-hand-tool")
    hand_btn.click()
    assert e2e_page.evaluate("() => document.body.classList.contains('text-selection-mode-active')") is True
    boxes_after = _token_boxes(e2e_page)
    for before, after in zip(boxes_before, boxes_after):
        assert abs(after["x"] - before["x"]) < 0.5
        assert abs(after["y"] - before["y"]) < 0.5
    hand_btn.click()
    assert e2e_page.evaluate("() => document.body.classList.contains('text-selection-mode-active')") is False


def test_e2e_03_pre_20261002_overview_uses_unified_primary_and_muted_peer_highlights(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 3.3 (Owner Item 2A): pre-20261002 Master Overview uses unified primary + muted-peer highlighting."""
    zid = e2e_world.seed_two_sentence_session("20260930101427", repeated_lemma=True)
    e2e_world.open_desk(e2e_page, zid)

    overview_tab = e2e_page.get_by_test_id("kw-tab-chip-1")
    overview_tab.click()
    expect(overview_tab).to_have_attribute("aria-selected", "true")

    assert e2e_page.evaluate("() => window.isLegacyOverviewContext()") is False

    haus_tokens = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]')
    assert haus_tokens.count() == 2

    # Same-Lemma OFF: clicking first Haus highlights only clicked primary occurrence, not peer.
    haus_tokens.first.click()
    first_cls = haus_tokens.first.get_attribute("class") or ""
    peer_cls_off = haus_tokens.nth(1).get_attribute("class") or ""
    assert "highlight-orange-active" in first_cls
    assert "highlight-orange-active" not in peer_cls_off
    assert "lemma-peer-highlight" not in peer_cls_off

    # Same-Lemma ON: peer occurrence gets muted lemma-peer-highlight (never legacy primary orange).
    e2e_page.get_by_test_id("kw-btn-same-lemma").click()
    peer_cls_on = haus_tokens.nth(1).get_attribute("class") or ""
    assert "lemma-peer-highlight" in peer_cls_on
    assert "highlight-orange-active" not in peer_cls_on
