"""E2E-01 (UC-01): Cold SSR render, JS hydration, workspace tabs, and reload restoration."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_01_smoke_cold_ssr_render_tabs_and_reload(e2e_world: E2EWorld, e2e_page) -> None:
    """UC-01 golden path: SSR first paint -> tab switching -> cold reload restores active card."""
    zid = e2e_world.seed_two_sentence_session("20261215060101")
    e2e_world.open_desk(e2e_page, zid)

    expect(e2e_page.get_by_test_id("kw-workspace-root")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-source-container")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-translation-container")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-lemma-table")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-workspace-tab-bar")).to_be_visible()
    expect(e2e_page.get_by_role("tablist")).to_be_visible()

    # Default container tab is Sentence 1 (seq 2), showing only Haus with zero foreign-card flash.
    tab_s1 = e2e_page.get_by_test_id("kw-tab-chip-2")
    expect(tab_s1).to_have_attribute("aria-selected", "true")
    expect(e2e_page.get_by_test_id("kw-lemma-row")).to_have_count(1)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Haus")

    # Switch to Master Overview (seq 1): both rows aggregate cleanly.
    tab_overview = e2e_page.get_by_test_id("kw-tab-chip-1")
    tab_overview.click()
    expect(tab_overview).to_have_attribute("aria-selected", "true")
    expect(e2e_page.get_by_test_id("kw-lemma-row")).to_have_count(2)

    # Switch to Sentence 2 (seq 3): only Baum appears.
    tab_s2 = e2e_page.get_by_test_id("kw-tab-chip-3")
    tab_s2.click()
    expect(tab_s2).to_have_attribute("aria-selected", "true")
    expect(e2e_page.get_by_test_id("kw-lemma-row")).to_have_count(1)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")
    e2e_world.flush_state(e2e_page)

    # Cold reload restores Sentence 2 active card cleanly.
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")


def test_e2e_01_keyboard_tab_switch_and_isolated_overview_selection(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Overview selection remains strictly isolated from per-sentence selection across reloads."""
    zid = e2e_world.seed_two_sentence_session("20261215060102")
    e2e_world.open_desk(e2e_page, zid)

    # Switch to Overview and select Haus row.
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    expect(e2e_page.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")
    overview_haus = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    overview_haus.click()
    expect(overview_haus).to_have_attribute("data-selected", "1")
    e2e_world.flush_state(e2e_page)

    # Switch to Sentence 1 via keyboard ']' (or tab chip) and verify S1 selection stays isolated.
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    s1_haus = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(s1_haus).to_have_attribute("data-selected", "0")

    # Keyboard tab navigation: reverse tab order is [1] [3] [2], so '[' moves from [2] to [3].
    e2e_page.keyboard.press("[")
    expect(e2e_page.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")

    # Return to Overview and reload: Overview selection survives intact.
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    e2e_world.flush_state(e2e_page)
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")
    expect(e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')).to_have_attribute(
        "data-selected", "1"
    )


def test_e2e_01_broken_sqlite_fails_explicitly(e2e_world: E2EWorld) -> None:
    """Missing/unreadable SQLite backend fails explicitly with CONFIGURATION_ERROR."""
    zid = e2e_world.seed_two_sentence_session("20261215060103")
    missing_db = e2e_world.tmp_path / "missing_dir" / "absent.db"
    e2e_world.config.set("storage", "sqlite_db_path", str(missing_db))
    e2e_world.paths["sqlite_db_path"] = missing_db

    status, payload = e2e_world.api_request("GET", f"/session/render?zid={zid}")
    assert status in (500, 503), (status, payload)
    err_code = payload.get("error_code") or (payload.get("data") or {}).get("error_code")
    assert err_code == "CONFIGURATION_ERROR", payload
