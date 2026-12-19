"""E2E-01 (UC-01): Cold SSR render, JS hydration, workspace tabs, and reload restoration."""
from __future__ import annotations

import re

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

    # Switch to Sentence 2 (seq 3): only Baum appears; view-only commit persists without edit save.
    tab_s2 = e2e_page.get_by_test_id("kw-tab-chip-3")
    with e2e_world.expect_client_view_commit(e2e_page, session_zid=zid, expected_active_card=3, forbid_edit_save=True):
        tab_s2.click()
    expect(tab_s2).to_have_attribute("aria-selected", "true")
    expect(e2e_page.get_by_test_id("kw-lemma-row")).to_have_count(1)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")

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
    e2e_world.flush_pending_saves(e2e_page)
    assert e2e_world.get_overview_selections(zid) == [(1, 0)]

    # Switch to Sentence 1 via keyboard ']' (or tab chip) and verify S1 selection stays isolated.
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    s1_haus = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(s1_haus).to_have_attribute("data-selected", "0")

    # Keyboard tab navigation: reverse tab order is [1] [3] [2], so '[' moves from [2] to [3].
    e2e_page.keyboard.press("[")
    expect(e2e_page.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")

    # Return to Overview and reload: view-only commit persists without submitting edits.
    with e2e_world.expect_client_view_commit(e2e_page, session_zid=zid, expected_active_card=1, forbid_edit_save=True):
        e2e_page.get_by_test_id("kw-tab-chip-1").click()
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
    assert status == 500, (status, payload)
    err_code = payload.get("error_code") or (payload.get("data") or {}).get("error_code")
    assert err_code == "CONFIGURATION_ERROR", payload


def test_e2e_01_workspace_tabs_canonical_delegation_and_malformed_json_fail_fast(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.5 Phase 3: WorkspaceTabs delegates fail-fast to window.* and malformed JSON islands fail fast."""
    zid = e2e_world.seed_two_sentence_session("20261216060104")
    e2e_world.open_desk(e2e_page, zid)

    # 1. WorkspaceTabs.switchToTab invokes canonical window.syncSelectionsToCardsAndState (zero shadow stub)
    spy_res = e2e_page.evaluate(
        """() => {
            const orig = window.syncSelectionsToCardsAndState;
            let calls = 0;
            window.syncSelectionsToCardsAndState = function() {
                calls += 1;
                return orig.apply(this, arguments);
            };
            try {
                window.WorkspaceTabs.switchToTab(1);
                window.WorkspaceTabs.switchToTab(3);
                return { calls };
            } finally {
                window.syncSelectionsToCardsAndState = orig;
            }
        }"""
    )
    assert spy_res["calls"] >= 2, spy_res

    # 2. Removing window.getTextBaseProvider fails fast inside WorkspaceTabs
    gtbp_probe = e2e_page.evaluate(
        """() => {
            const orig = window.getTextBaseProvider;
            const prevFinished = window.AppState && window.AppState.isFinished;
            const prevResolved = window._kwWatchdogResolved;
            window.getTextBaseProvider = undefined;
            if (window.AppState) window.AppState.isFinished = false;
            window._kwWatchdogResolved = false;
            try {
                try {
                    window.WorkspaceTabs.getTranslationHtml({ sentence_idx: 1, translated_text: '' });
                    return { threw: false, message: '' };
                } catch (err) {
                    return { threw: true, message: String((err && err.message) || err) };
                }
            } finally {
                window.getTextBaseProvider = orig;
                if (window.AppState) window.AppState.isFinished = prevFinished;
                window._kwWatchdogResolved = prevResolved;
            }
        }"""
    )
    assert gtbp_probe["threw"] is True, gtbp_probe
    assert "Required canonical getTextBaseProvider helper is unavailable" in gtbp_probe["message"]

    # 3. Malformed #mismatch-info JSON fails fast on startup (using disposable page for expected pageerror)
    raw_html = e2e_page.content()
    bad_html = re.sub(
        r'<script id="mismatch-info" type="application/json">.*?</script>',
        '<script id="mismatch-info" type="application/json">{broken json</script>',
        raw_html,
        count=1,
        flags=re.DOTALL,
    )
    assert bad_html != raw_html
    tmp_page = e2e_page.context.new_page()
    try:
        errors: list[str] = []
        tmp_page.on("pageerror", lambda err: errors.append(str(err)))
        tmp_page.set_content(bad_html, wait_until="load")
        assert any("Malformed #mismatch-info JSON" in msg for msg in errors), errors
    finally:
        tmp_page.close()
