"""E2E-09 (UC-09): Language verification modal (Yes/No/error retention) and persistent UI preferences."""
from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from kardenwort_state_runtime import preference_store
from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_09_smoke_ui_preferences_persist_and_modal_no_dismisses(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-09 golden path: UI preferences survive reload without mutating config.ini; modal No dismisses."""
    zid = e2e_world.seed_two_sentence_session("20261215060901")
    config_bytes_before = e2e_world.config_path.read_bytes()

    e2e_world.open_desk(e2e_page, zid)
    with e2e_page.expect_response(lambda r: "/api/v1/state/preferences" in r.url or "/api/v1/config" in r.url):
        e2e_page.get_by_test_id("kw-btn-same-lemma").click()
    with e2e_page.expect_response(lambda r: "/api/v1/state/preferences" in r.url or "/api/v1/config" in r.url):
        e2e_page.get_by_test_id("kw-btn-filter-selected").click()

    e2e_world.reload_desk(e2e_page)
    assert e2e_page.evaluate("() => Boolean(window.AppState && window.AppState.highlightSameLemma)") is True
    assert e2e_page.evaluate("() => Boolean(window.AppState && window.AppState.filterSelectedOnly)") is True
    assert e2e_world.config_path.read_bytes() == config_bytes_before

    # Trigger language verification modal and verify No dismisses cleanly.
    e2e_page.evaluate(
        "args => window.showLanguageVerificationModal(args)",
        {
            "detected_language": "de",
            "expected_language": "en",
            "detected_name": "German",
            "expected_name": "English",
            "text": "Das Haus ist gross.",
            "session_zid": zid,
        },
    )
    modal = e2e_page.get_by_test_id("kw-lang-modal")
    expect(modal).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-btn-lang-yes")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-btn-lang-no")).to_be_visible()

    with e2e_page.expect_response(lambda r: "/api/v1/render" in r.url):
        e2e_page.get_by_test_id("kw-btn-lang-no").click()
    expect(modal).to_be_hidden()


def test_e2e_09_language_modal_yes_reprocess_and_retains_error_on_failure(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Modal stays visible with inline alert on failed Yes reprocess, then succeeds when backend recovers."""
    e2e_world.config.set("settings", "default_language", "en")
    preference_store(e2e_world.config, e2e_world.paths).set("default_language", "en")

    zid = e2e_world.seed_two_sentence_session("20261215060902", language="en")
    e2e_world.open_desk(e2e_page, zid)

    e2e_page.evaluate(
        "args => window.showLanguageVerificationModal(args)",
        {
            "detected_language": "de",
            "expected_language": "en",
            "detected_name": "German",
            "expected_name": "English",
            "text": "Das Haus ist gross.",
            "session_zid": zid,
        },
    )
    modal = e2e_page.get_by_test_id("kw-lang-modal")
    expect(modal).to_be_visible()

    def fail_render(route) -> None:
        route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"status": "error", "message": "Simulated render failure"}),
        )

    e2e_page.route("**/api/v1/render", fail_render)
    e2e_page.get_by_test_id("kw-btn-lang-yes").click()

    expect(modal).to_be_visible()
    err_box = e2e_page.get_by_test_id("kw-lang-modal-error")
    expect(err_box).to_be_visible()
    expect(err_box).to_contain_text("Simulated render failure")

    # Recover and click Yes again -> persists 'de' active study language in SQLite preferences.
    e2e_page.unroute("**/api/v1/render", fail_render)
    with e2e_page.expect_response(lambda r: "/api/v1/render" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-lang-yes").click()

    stored_lang = preference_store(e2e_world.config, e2e_world.paths).get("default_language")
    assert stored_lang == "de"


def test_e2e_09_step722_phase6_f11_browser_import_conflict_retains_keys_and_reconciles(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Task 6.3: Failed/conflicting browser-state import retains localStorage/sessionStorage keys until acknowledged."""
    zid = e2e_world.seed_two_sentence_session("20261225060909")
    store = preference_store(e2e_world.config, e2e_world.paths)
    store.set("highlight_same_lemma", False)
    store.set("filter_selected_only", False)

    # Pre-seed legacy browser recovery keys on the controller origin before opening Desk
    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.evaluate(
        """(sessionZid) => {
            localStorage.setItem('kw_highlight_same_lemma', 'true');
            localStorage.setItem('kw_filter_selected_only', 'true');
            sessionStorage.setItem('kw_active_card_' + sessionZid, '2');
        }""",
        zid,
    )

    # Open Desk: legacy import modal appears with both buttons enabled
    e2e_page.goto(e2e_world.desk_url(zid), wait_until="domcontentloaded")
    dialog = e2e_page.get_by_test_id("legacy-state-import")
    expect(dialog).to_be_visible()
    accept_btn = dialog.get_by_role("button", name="Import browser settings")
    keep_btn = dialog.get_by_role("button", name="Keep database settings")
    expect(accept_btn).to_be_enabled()
    expect(keep_btn).to_be_enabled()

    # Mutate SQLite preference concurrently so the browser's initially loaded revision becomes stale -> 409 ROW_STALE!
    store.set("highlight_same_lemma", False)

    with e2e_page.expect_response(lambda r: "/api/v1/browser-state/import" in r.url and r.status == 409):
        accept_btn.click()

    # On 409 conflict: dialog stays open with retryable buttons, error shown, and legacy browser keys are RETAINED!
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Import not saved")
    expect(accept_btn).to_be_enabled()
    expect(keep_btn).to_be_enabled()
    retained = e2e_page.evaluate(
        """(sessionZid) => ({
            hl: localStorage.getItem('kw_highlight_same_lemma'),
            fl: localStorage.getItem('kw_filter_selected_only'),
            card: sessionStorage.getItem('kw_active_card_' + sessionZid),
        })""",
        zid,
    )
    assert retained == {"hl": "true", "fl": "true", "card": "2"}

    # Explicit retry uses reconciled revisions from 409 current -> 200 OK, commits preferences, and ONLY THEN removes keys
    with e2e_page.expect_response(lambda r: "/api/v1/browser-state/import" in r.url and r.status == 200):
        accept_btn.click()

    expect(dialog).to_be_hidden()
    cleared = e2e_page.evaluate(
        """(sessionZid) => ({
            hl: localStorage.getItem('kw_highlight_same_lemma'),
            fl: localStorage.getItem('kw_filter_selected_only'),
            card: sessionStorage.getItem('kw_active_card_' + sessionZid),
        })""",
        zid,
    )
    assert cleared == {"hl": None, "fl": None, "card": None}
    snap = store.snapshot()["values"]
    assert snap["highlight_same_lemma"] is True and snap["filter_selected_only"] is True
